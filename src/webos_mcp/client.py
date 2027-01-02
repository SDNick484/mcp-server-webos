"""One long-lived connection per TV, plus a cache of the state the TV pushes.

Like the Shield's Android TV Remote protocol, and unlike the Onkyo's eISCP, a
webOS TV keeps one WebSocket open and *pushes* changes over subscriptions
(power, foreground app, volume, inputs, what is playing). So each TvClient
owns that connection for the life of the server, keeps the latest values for
get_status, and a supervisor task keeps it up. What can go wrong, and what
this class does about it:

  - The TV is off. Its WebSocket is gone (unless it is in a networked standby,
    ASSUMPTION W-STANDBY-SOCKET), so the supervisor tries again every ~10 s,
    with jitter. A try against a TV that is off is a TCP SYN to port 3001 and
    one to 3000, each timing out after 2 s: cheap, and it means a TV turned on by
    a remote shows up here within ~15 s. After a drop it retries at 1, 2, 4 and
    8 s first, and right after set_power on it waits a second between tries.
  - While it is down, get_status shows the last values, marked stale with
    as_of, plus why (error). A get_status on a stale TV first makes one
    connect attempt of at most 3 s (unless one was made in the last 5 s), so
    "check status first" gets a fresh answer.
  - The TV no longer accepts the stored key (reset, or a firmware update:
    ASSUMPTION W-KEY-SURVIVES). It would show the pairing dialog on every
    attempt, so the first KeyNotAccepted marks it needs_pairing and the
    supervisor stops trying until `pair` writes a new key to keys.json, which
    it notices (no restart needed).
  - The TV refuses a registration that carries the stored key, as one that is
    still starting can (ASSUMPTION W-REG-BOOTING). That is an ordinary failed
    attempt: no dialog was shown, so it is retried like any other.
  - Another device answers at the TV's address (DHCP gave it away). The key
    is never sent to it (compat.WrongDevice); the supervisor looks for the TV
    by SSDP and recognizes it only by the deviceUUID `pair` saved
    (ASSUMPTION W-UUID-STABLE). The same search runs every 5 minutes while
    the TV has been unreachable for over a minute. Never guess a device.
  - Home Assistant (or LG's phone app) may hold its own connection to the same
    TV at the same time; each client pairs separately (ASSUMPTION W-MULTI-CLIENT).
  - Log lines only on a change of state ("reachable -> unreachable"), not on
    every failed attempt against a TV that is simply off.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import logging
import random
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote

import aiohttp
from aiowebostv import endpoints as ep
from aiowebostv.exceptions import (
    WebOsTvCommandError,
    WebOsTvConnectionError,
    WebOsTvPairError,
    WebOsTvServiceNotFoundError,
)
from aiowebostv.models import WebOsTvState
from typing_extensions import TypedDict

from . import config, discovery, keystore, picture, probe, wol
from .compat import (
    CompatClient,
    KeyNotAccepted,
    PairingRefused,
    Refused,
    WrongCertificate,
    WrongDevice,
    ask,
    describe,
)
from .config import Settings, TvSettings, name_key
from .errors import Unreachable, WebOsError
from .lookup import unknown_with_suggestions
from .ratelimit import TokenBucket, refusal
from .tasks import spawn_task, stop_task

log = logging.getLogger(__name__)

Power = Literal["on", "screen_off", "standby", "off"]
Outcome = Literal["done", "unchanged", "dry_run"]

# The screen-off endpoints: webOS 5 and later, then webOS 4 (ASSUMPTION W-SCREEN-OFF).
SCREEN_OFF_URIS = (ep.TURN_OFF_SCREEN, "com.webos.service.tv.power/turnOffScreen")
SCREEN_ON_URIS = (ep.TURN_ON_SCREEN, "com.webos.service.tv.power/turnOnScreen")
# "active" only: "passive" can't be undone without unplugging the TV. Not an argument anywhere.
SCREEN_PAYLOAD = {"standbyMode": "active"}

MEDIA_ACTIONS: dict[str, str] = {
    "play": ep.MEDIA_PLAY,
    "pause": ep.MEDIA_PAUSE,
    "stop": ep.MEDIA_STOP,
    "rewind": ep.MEDIA_REWIND,
    "fast_forward": ep.MEDIA_FAST_FORWARD,
}

# Sound outputs where volume belongs to another device (ASSUMPTION W-SOUND-OUTPUT, W-VOLUME-ARC).
EXTERNAL_OUTPUTS = ("external_", "bt_soundbar", "lineout")

# --- text input (the TV's IME service) -------------------------------------------------
# Seen on all three TVs (2026-11-09). Every one of these answers returnValue true whether or not a
# text field has focus, and whether or not anything was typed (ASSUMPTION W-IME-TEXT), so the reply
# proves nothing. What does tell: the registerRemoteKeyboard subscription, whose currentWidget says
# whether a *system* text field has focus (ASSUMPTION W-IME-FOCUS). Apps that draw their own keyboard
# (YouTube, Netflix) never get one, so typing there is refused instead of silently doing nothing.
IME_KEYBOARD = "com.webos.service.ime/registerRemoteKeyboard"  # aiowebostv has no constant for it
IME_INSERT = ep.INSERT_TEXT
IME_DELETE = ep.SEND_DELETE
IME_ENTER = ep.SEND_ENTER
# s: aiowebostv bounds its own close, at 1 s for the WebSockets and 5 s for the rest. This is shorter than the two
# together; what is left of the close goes on in the background (disconnect()'s docstring says so).
DISCONNECT_TIMEOUT = 3.0
MAX_TEXT = 200  # a search box, a name, a code: not a document
MAX_DELETE = 100
MAX_QUERY = 100
# A dry run sends nothing, and subscribing to the keyboard is still a request to the TV
UNCHECKED_FOCUS = "not checked in a dry run: whether a text field has focus"
HOME_APP = "com.webos.app.home"  # the home screen; not a launch point, so it has no title (G1, C5)

# App searches by deep link: the server owns the URL, the model only supplies the query, so this is
# not a URL tool. Only apps in this table, and only when allow-listed and installed. ASSUMPTION
# W-YOUTUBE-SEARCH: https://www.youtube.com/tv?q=... opens results on webOS 6.5 and 10.3; webOS 3.9
# ignores contentTarget entirely; other URL shapes (#/search?q=, /results?search_query=) don't search.
SEARCH_LINKS: dict[str, tuple[str, str]] = {
    "youtube": ("youtube.leanback.v4", "https://www.youtube.com/tv?q={query}"),
}
SEARCH_MIN_PLATFORM = 4  # the C7 (3.9.3) ignores it, the G1 (6.5.3) doesn't; 4 and 5 are untested


def platform_major(platform: str | None) -> int | None:
    """The major number of deviceOSReleaseVersion ("10.3.1" -> 10), or None."""
    head = (platform or "").split(".", 1)[0]
    return int(head) if head.isdigit() else None


def checked_text(text: str, limit: int, what: str = "text") -> str:
    """Text the model wants typed: one line of printable characters, bounded. Raises WebOsError.

    The schema already bounds the length; this also refuses control and format characters (a newline
    would act differently per field, and invisible characters have no business in a search box)."""
    if not text.strip():
        raise WebOsError(f"The {what} is empty.")
    if len(text) > limit:
        raise WebOsError(f"The {what} is {len(text)} characters; the limit is {limit}.")
    bad = sorted({f"U+{ord(ch):04X}" for ch in text if unicodedata.category(ch)[0] == "C"})
    if bad:
        hint = " To press Enter, use webos_submit_text." if "U+000A" in bad or "U+000D" in bad else ""
        raise WebOsError(f"The {what} has control or invisible characters ({', '.join(bad[:5])}).{hint}")
    return text


class _Keyboard:
    """What registerRemoteKeyboard has said so far, for the length of one text action."""

    def __init__(self) -> None:
        self.widget: dict[str, Any] = {}
        self.pushes = 0

    async def on_push(self, payload: Any) -> None:
        # The first reply on a TV with nothing focused may have no currentWidget at all (the C7 and C5
        # on an HDMI input or the home screen); that means no field, the same as {"focus": false}.
        if isinstance(payload, dict) and isinstance(payload.get("currentWidget"), dict):
            self.widget = dict(payload["currentWidget"])
        self.pushes += 1

    @property
    def focused(self) -> bool:
        return self.widget.get("focus") is True

    @property
    def length(self) -> int | None:
        """How many characters the field holds, on TVs that say (ASSUMPTION W-IME-LENGTH)."""
        n = self.widget.get("surroundingTextLength")
        return n if isinstance(n, int) and not isinstance(n, bool) else None


def clean(text: Any, limit: int = 64) -> str:
    """A string from the TV (an app title, an input label), made safe to hand to the model:
    no control or format characters, whitespace collapsed, bounded. It is data, never instructions."""
    s = "".join(ch for ch in str(text) if unicodedata.category(ch)[0] != "C")
    s = " ".join(s.split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


class Foreground(TypedDict):
    id: str
    title: str | None


class NowPlaying(TypedDict):
    app: str
    title: str | None
    play_state: str


class Status(TypedDict):
    tv: str
    model: str | None
    host: str
    platform: str | None  # deviceOSReleaseVersion, e.g. "10.3.1" (webOS 25)
    paired: bool
    needs_pairing: bool
    dry_run: bool  # true: actions are reported, not sent
    reachable: bool
    # True when not reachable now: the values are the last ones the TV pushed, at as_of.
    stale: bool
    as_of: str | None
    error: str | None
    # "off" means not answering: off, or off the network. "standby": answering, and either screen and sound are
    # off or the TV has announced that it is shutting down.
    power: Power
    power_raw: str | None  # the TV's own power state string, if it reports one
    foreground_app: Foreground | None
    input: str | None  # the HDMI input's label, when one is in front
    now_playing: NowPlaying | None
    volume: int | None
    muted: bool | None
    sound_output: str | None
    volume_owner: Literal["tv", "external", "unknown"]
    volume_syncable: bool | None  # does a level set on the TV reach the sound device; None: it doesn't say
    capabilities: list[str]
    limitations: list[str]
    warnings: list[str]


class Picture(TypedDict):
    tv: str
    foreground_app: Foreground | None
    input: str | None  # the HDMI input's label, when one is in front
    picture_mode: str | None  # the TV's own name for it
    signal: picture.Signal | None  # from the mode's name; None when the TV didn't say the mode
    settings: dict[str, int | str]
    unavailable: list[str]  # keys this TV refused, or left out of its reply


def _picture_value(key: str, raw: Any) -> int | str:
    if key in picture.NUMERIC_KEYS and not isinstance(raw, bool):
        with contextlib.suppress(ValueError):
            return int(str(raw))
    return clean(raw)


@dataclasses.dataclass
class Result:
    """What an action did: server.py turns it into an ActionResult."""

    detail: str
    sent: list[str]
    outcome: Outcome = "done"
    warnings: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _Cache:
    """The TV's last pushed state. Kept across disconnects (that is what stale means)."""

    power: dict[str, Any] = dataclasses.field(default_factory=dict)
    app_id: str | None = None
    volume: int | None = None
    muted: bool | None = None
    sound_output: str | None = None
    volume_status: dict[str, Any] = dataclasses.field(default_factory=dict)  # never returned as it is
    apps: dict[str, Any] = dataclasses.field(default_factory=dict)
    inputs: dict[str, Any] = dataclasses.field(default_factory=dict)
    media: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    is_on: bool = False
    is_screen_on: bool = False


ClientFactory = Callable[..., CompatClient]
Finder = Callable[[float], Awaitable[list[str]]]
Prober = Callable[[str], Awaitable[probe.Hello | None]]


async def _ssdp(timeout: float) -> list[str]:
    return await discovery.discover(timeout)


async def _probe(host: str) -> probe.Hello | None:
    return await probe.any_hello(host)


class TvClient:
    poll_interval = 10.0  # while off
    jitter = 2.0
    drop_retries = (1.0, 2.0, 4.0, 8.0)  # right after a connection drops
    fast_poll = 1.0  # after set_power on
    # One whole attempt, a backstop over aiowebostv's own timeouts: 2 s for port 3001 and 2 s for 3000 leave
    # 21 s for the handshake, whose slowest step is 10 s.
    connect_timeout = 25.0
    # get_status's own attempt on a stale TV. Enough unless port 3001 is there but silent, which takes 2 s of it
    # (ASSUMPTION W-WSS-ATTEMPT); the supervisor's next attempt has the time.
    refresh_timeout = 3.0
    refresh_min_age = 5.0
    watch_interval = 5.0  # how often a TV waiting for pairing checks keys.json
    rediscover_after = 60.0
    rediscover_every = 300.0
    wake_wait = 45.0  # ASSUMPTION W-WAKE-TIME: the C5 took ~10 s to show a picture, 17-18 s to answer
    confirm_wait = 10.0
    ime_wait = 2.0  # the G1 and C5 pushed the field's new length within ~100 ms
    # One picture-settings request. aiowebostv waits 20 s; the tuner gave up after 6.
    request_timeout = 6.0

    def __init__(
        self,
        tv: TvSettings,
        settings: Settings,
        client_factory: ClientFactory = CompatClient,
        finder: Finder = _ssdp,
        prober: Prober = _probe,
    ) -> None:
        self.tv = tv
        self.settings = settings
        self._factory = client_factory
        self._finder = finder
        self._prober = prober
        self.client: CompatClient | None = None
        self.cache = _Cache()
        self.reachable = False
        self.as_of: float | None = None  # wall clock of the last pushed value
        self.error: str | None = None
        self.needs_pairing = False
        self.screen_unsupported = False
        self.ime_unsupported = False  # registerRemoteKeyboard answered 404
        self.ime_reports_length: bool | None = None  # learned on the first focused field (W-IME-LENGTH)
        self.picture_keys: tuple[str, ...] | None = None  # the ones that work, once a whole list was refused
        # The (app, signal) they were learned under: a TV may know a key in HDR that it refuses in SDR
        self._picture_learned_in: tuple[str | None, picture.Signal | None] | None = None
        self.picture_unshared = False  # every key answered 401 or 404 (W-PICTURE-READ)
        self.moved_from: str | None = None
        self.last_attempt = 0.0
        self.down_since = time.monotonic()
        self._last_search = float("-inf")
        self._fast_until = 0.0
        self._kick = asyncio.Event()
        self._connect_lock = asyncio.Lock()
        self.lock = asyncio.Lock()  # one action at a time on this TV
        self._task: asyncio.Task[None] | None = None
        self._pending: CompatClient | None = None
        self._stamp = keystore.stamp()
        self._power_bucket = TokenBucket(capacity=2.0, rate=1.0 / 20.0)
        self._key_bucket = TokenBucket(capacity=10.0, rate=3.0)

    # --- lifecycle -------------------------------------------------------------------
    @property
    def name(self) -> str:
        return self.tv.name

    async def start(self) -> None:
        self._task = asyncio.create_task(self._supervise(), name=f"webos-{self.name}")

    async def stop(self) -> None:
        await stop_task(self._task, 5.0, f"{self.name}'s connection")
        self._task = None
        await self._drop_client()

    def kick(self) -> None:
        """Wake the supervisor now instead of at its next scheduled try."""
        self._kick.set()

    # --- the supervisor ----------------------------------------------------------------
    async def _supervise(self) -> None:
        delays: list[float] = []
        while True:
            try:
                if self.client is not None and self.client.is_connected():
                    await self._until_disconnected()
                    delays = list(self.drop_retries)
                    continue
                if not self.needs_pairing and keystore.stamp() != self._stamp:
                    self._reload_pairing()  # re-paired while unreachable (after a certificate change, say)
                key = keystore.get(self.tv.uuid)
                if key is None or self.needs_pairing:
                    if key is None:
                        self.needs_pairing = True
                        self.error = (
                            f"not paired: run `mcp-server-webos pair --host {self.tv.host} --name '{self.name}'`"
                        )
                    await self._wait_for_new_key()
                    continue
                if await self._attempt(key, self.connect_timeout):
                    continue
                await self._maybe_rediscover()
                if self.needs_pairing:
                    continue
                if time.monotonic() < self._fast_until:
                    delay = self.fast_poll
                elif delays:
                    delay = delays.pop(0)
                else:
                    delay = self.poll_interval + random.uniform(-self.jitter, self.jitter)
                await self._sleep(delay)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s: the connection supervisor failed; it will try again", self.name)
                await self._sleep(self.fast_poll if time.monotonic() < self._fast_until else self.poll_interval)

    async def _sleep(self, delay: float) -> None:
        self._kick.clear()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._kick.wait(), max(0.0, delay))

    async def _until_disconnected(self) -> None:
        client = self.client
        task = client.connect_task if client is not None else None
        if task is not None:
            await asyncio.wait({task})
        await self._drop_client()
        self._set_reachable(False, "the connection closed")

    async def _wait_for_new_key(self) -> None:
        """Sleep until `pair` writes keys.json, then try again with what it wrote."""
        while keystore.stamp() == self._stamp:
            await self._sleep(self.watch_interval)
        self._reload_pairing()
        self.needs_pairing = False
        self.error = None
        log.info("%s: new pairing found; connecting", self.name)

    def _reload_pairing(self) -> None:
        """Take this TV's entry from config.json as `pair` last wrote it (address, certificate)."""
        self._stamp = keystore.stamp()
        fresh = config.load_settings().tv(self.name)
        if fresh is not None:
            self.tv = fresh

    async def _attempt(self, key: str, timeout: float) -> bool:
        """One connect attempt. True if connected."""
        async with self._connect_lock:
            if self.client is not None and self.client.is_connected():
                return True
            self.last_attempt = time.monotonic()
            client = self._factory(self.tv.host, key, expected_uuid=self.tv.uuid, expected_cert=self.tv.cert_sha256)
            self._pending = client
            await client.register_state_update_callback(functools.partial(self._on_state, client))
            try:
                async with asyncio.timeout(timeout):
                    await client.connect()
            except KeyNotAccepted:
                # ASSUMPTION W-STALE-KEY: retrying would show the dialog again and again
                await self._discard(client)
                self._key_refused()
                return False
            except PairingRefused as exc:
                await self._discard(client)
                self._pairing_lost(f"the TV refused the registration: {exc}")
                return False
            except WrongCertificate as exc:
                await self._discard(client)
                self._set_reachable(
                    False,
                    f"{exc}. If the TV had a firmware update or a reset, re-pair: `mcp-server-webos pair --host "
                    f"{self.tv.host} --name '{self.name}'`. Otherwise another device is at this address",
                )
                self._last_search = float("-inf")  # search now
                return False
            except WrongDevice:
                await self._discard(client)
                self._set_reachable(False, f"another device answers at {self.tv.host}; looking for the TV")
                self._last_search = float("-inf")  # search now
                return False
            except WebOsTvPairError as exc:
                await self._discard(client)
                self._pairing_lost(str(exc) or "pairing failed")
                return False
            except (TimeoutError, WebOsTvConnectionError) as exc:
                # Includes a close before the hello (ASSUMPTION W-HELLO-1008): still starting, e.g. waking; the
                # next attempt usually works.
                # Also compat.RegistrationRefused: an error for a registration with the stored key (ASSUMPTION
                # W-REG-BOOTING). Retrying doesn't break the rule against looping the pairing dialog, because the
                # TV refused before showing one. An error after a PROMPT is a WebOsTvPairError, above.
                await self._discard(client)
                if client.prompt_open:  # our own timeout ended it with the dialog up: that was KeyNotAccepted
                    self._key_refused()
                else:
                    self._set_reachable(False, describe(exc))
                return False
            except asyncio.CancelledError:
                # A tool call that was cancelled, or shutdown. The library's attempt goes on without its caller
                # and would stay connected, or show the pairing dialog, with nobody owning it: end it here.
                if client.prompt_open:
                    self._key_refused()
                await self._discard(client)
                raise
            finally:
                self._pending = None
            self.client = client
            self._connected(client, key)
            return True

    async def _discard(self, client: CompatClient) -> None:
        """Disconnect, waiting at most DISCONNECT_TIMEOUT: a TV that stops answering must not hold us up."""
        # asyncio.wait, not wait_for: Python can drop a cancel inside wait_for (see tasks.py).
        task = spawn_task(client.disconnect(), name=f"webos-{self.name}-disconnect", on_error=lambda _exc: None)
        try:
            await asyncio.wait({task}, timeout=DISCONNECT_TIMEOUT)
        finally:
            if not task.done():
                task.cancel()

    async def _drop_client(self) -> None:
        client, self.client = self.client, None
        if client is not None:
            await self._discard(client)

    def _key_refused(self) -> None:
        self._pairing_lost("the TV no longer accepts the stored key (reset, or a firmware update?)")

    def _pairing_lost(self, why: str) -> None:
        self.needs_pairing = True
        self._stamp = keystore.stamp()
        self._set_reachable(
            False, f"{why}. Re-pair: `mcp-server-webos pair --host {self.tv.host} --name '{self.name}'`"
        )
        log.warning("%s: needs pairing: %s", self.name, why)

    def _connected(self, client: CompatClient, key: str) -> None:
        if client.client_key and client.client_key != key and self.tv.uuid:
            keystore.put(self.tv.uuid, client.client_key)  # accepted on the TV during the grace period
            self._stamp = keystore.stamp()
        platform = probe.Hello(self.tv.host, 0, client.tv_info.hello).platform
        if platform and platform != self.tv.platform:
            log.info("%s: platform is now %s (was %s)", self.name, platform, self.tv.platform)
            config.update_tv(self.name, platform=platform)
            self.tv = dataclasses.replace(self.tv, platform=platform)
        self.picture_keys = None  # learned again per connection, so a one-off error reply isn't kept for good
        self._set_reachable(True, None)
        self.as_of = time.time()

    def _set_reachable(self, value: bool, error: str | None) -> None:
        if value != self.reachable:
            if value:
                log.info("%s: unreachable -> reachable (platform %s)", self.name, self.tv.platform or "?")
            else:
                log.info("%s: reachable -> unreachable (%s)", self.name, error)
                self.down_since = time.monotonic()
        self.reachable = value
        self.error = error

    async def _maybe_rediscover(self) -> None:
        now = time.monotonic()
        if not self.tv.uuid or self.needs_pairing:
            return
        due = now - self.down_since >= self.rediscover_after or self._last_search == float("-inf")
        if not due or now - self._last_search < self.rediscover_every:
            return
        self._last_search = now
        await self.rediscover()

    async def rediscover(self) -> str | None:
        """Look for the TV by SSDP; adopt a new address only on a deviceUUID match, and the saved certificate's."""
        try:
            hosts = await self._finder(3.0)
        except OSError as exc:
            log.debug("%s: SSDP search failed: %s", self.name, exc)
            return None
        for host in hosts:
            if host == self.tv.host:
                continue
            hello = await self._prober(host)
            if hello is not None and hello.uuid and hello.uuid == self.tv.uuid:
                if self.tv.cert_sha256 and hello.cert_sha256 != self.tv.cert_sha256:
                    # ASSUMPTION W-TLS-CERT: a deviceUUID can be repeated by any device
                    log.warning("%s: a device gives its identity but not its TLS certificate; ignored", self.name)
                    continue
                old = self.tv.host
                config.update_tv(self.name, host=host)
                self.tv = dataclasses.replace(self.tv, host=host)
                self.moved_from = old
                log.info("%s: found at a new address (was %s)", self.name, old)
                self.kick()
                return host
        return None

    async def connect_once(self, timeout: float = 10.0) -> bool:
        """One attempt, outside the supervisor (the `check` command)."""
        key = keystore.get(self.tv.uuid)
        if key is None:
            self.needs_pairing = True
            self.error = "not paired"
            return False
        return await self._attempt(key, timeout)

    async def refresh(self) -> None:
        """get_status's bounded refresh of a stale TV: one try, at most refresh_timeout."""
        if self.reachable or self.needs_pairing or time.monotonic() - self.last_attempt < self.refresh_min_age:
            return
        key = keystore.get(self.tv.uuid)
        if key is not None:
            await self._attempt(key, self.refresh_timeout)

    # --- pushed state ------------------------------------------------------------------
    async def _on_state(self, client: CompatClient, state: WebOsTvState) -> None:
        # aiowebostv calls this once more with a cleared state as it disconnects; keep the
        # last real values instead (that is what stale means). The first real call comes
        # before connect() returns, while the client is still pending.
        if client not in (self.client, self._pending) or not client.do_state_update or client.connection is None:
            return
        self.cache = _Cache(
            power=dict(state.power_state or {}),
            app_id=state.current_app_id,
            volume=state.volume,
            muted=state.muted,
            sound_output=state.sound_output,
            volume_status=dict(state.volume_status or {}),
            apps=dict(state.apps or {}),
            inputs=dict(state.inputs or {}),
            media=list(state.media_state or []),
            is_on=state.is_on,
            is_screen_on=state.is_screen_on,
        )
        self.as_of = time.time()

    def power(self) -> Power:
        if not self.reachable:
            return "off"
        raw = self.cache.power.get("state")
        if raw in ("Active", "Screen Saver"):
            # ASSUMPTION W-SHUTDOWN-PROCESSING: a TV going down keeps saying "Active" and puts the news in
            # "processing". aiowebostv reads that into is_on, so its phrase list isn't repeated here.
            return "on" if self.cache.is_on else "standby"
        if raw == "Screen Off":
            return "screen_off"
        if raw in ("Active Standby", "Suspend", "Power Off"):
            return "standby"
        # No getPowerState (ASSUMPTION W-C7-NO-POWERSTATE): aiowebostv infers it from the foreground app
        return "on" if self.cache.is_on else "standby"

    def volume_owner(self) -> Literal["tv", "external", "unknown"]:
        if self.tv.volume_owner != "auto":
            return self.tv.volume_owner
        out = self.cache.sound_output
        if out is None:
            return "unknown"
        return "external" if out.startswith(EXTERNAL_OUTPUTS) else "tv"

    def volume_syncable(self) -> bool | None:
        """What the TV says about passing a volume level on to the sound device (ASSUMPTION W-VOLUME-SYNCABLE).

        Only a boolean from one of the two known keys comes out: the dictionary holds transport keys too on
        old firmware. It informs get_status and decides nothing: volume_owner alone gates set_volume."""
        for key in ("volumeSyncable", "supportvolume"):  # webOS 22 and later, then webOS 4.x
            value = self.cache.volume_status.get(key)
            if isinstance(value, bool):
                return value
        return None

    def _app_title(self, app_id: str | None) -> str | None:
        if not app_id:
            return None
        # An input's label is the user's name for it ("Onkyo"); the TV may also list the input as a
        # launch point, with a generic title ("HDMI 1"), so the input wins.
        inp = self.cache.inputs.get(app_id)
        if isinstance(inp, dict) and inp.get("label"):
            return clean(inp["label"])
        app = self.cache.apps.get(app_id)
        if isinstance(app, dict):
            return clean(app.get("title") or app_id)
        return None

    def _input_label(self) -> str | None:
        inp = self.cache.inputs.get(self.cache.app_id or "")
        return clean(inp.get("label") or inp.get("id")) if isinstance(inp, dict) else None

    def _foreground(self) -> Foreground | None:
        app_id = self.cache.app_id
        return {"id": clean(app_id, 128), "title": self._app_title(app_id)} if app_id else None

    def _now_playing(self) -> NowPlaying | None:
        # ASSUMPTION W-NOW-PLAYING: app and play state only; webOS doesn't say the title
        for m in self.cache.media:
            state = m.get("playState")
            if isinstance(m, dict) and isinstance(state, str) and state:
                app = str(m.get("appId") or "")
                return {"app": app, "title": self._app_title(app), "play_state": clean(state, 20)}
        return None

    def capabilities(self) -> tuple[list[str], list[str]]:
        caps: list[str] = ["status"]
        limits: list[str] = []
        if self.needs_pairing:
            limits.append(f"everything: {self.error or 'not paired'}")
            return caps, limits
        if self.tv.macs:
            caps.append("power_on")
        else:
            limits.append("power_on: no MAC address saved (re-run pair while the TV is on, or pair --mac)")
        caps.append("power_off")
        if self.reachable and not self.cache.power:
            limits.append("power state: inferred from the foreground app (this TV doesn't report one)")
        if self.screen_unsupported:
            limits.append("screen: this TV has no screen-off command")
        else:
            caps.append("screen")
        caps += ["sources", "media_control"]
        if self.client is not None and self.client.buttons_denied:
            limits.append("keys: the TV refused the button socket; media_control still works")
        else:
            caps.append("keys")
        if self.ime_unsupported:
            limits.append("text_input: this TV has no text input service; walk the on-screen keyboard with keys")
        else:
            caps.append("text_input")
            limits.append(
                "text_input: only into system text fields (LG's own search box and others that use the TV's "
                "keyboard). Apps that draw their own keyboard, such as YouTube and Netflix, don't take it: use "
                "app_search for YouTube, or keys on the app's keyboard"
            )
            if self.ime_reports_length is False:
                limits.append("text_input: this TV doesn't report what a field holds, so typing is sent unconfirmed")
        if self.picture_unshared:
            limits.append("picture: this TV doesn't share its picture settings, so webos_get_picture can't read them")
        search_limit = self._search_limitation()
        if search_limit is None:
            caps.append("app_search")
        elif search_limit:
            limits.append(f"app_search: {search_limit}")
        owner = self.volume_owner()
        if owner == "external":
            limit = f"volume: belongs to the receiver (sound output {self.cache.sound_output}); use its own server"
            if self.volume_syncable() is True:
                limit += (
                    '. The TV reports that this device follows its volume: to set it from here, set "volume_owner": '
                    '"tv" for this TV in config.json'
                )
            limits.append(limit)
        elif owner == "unknown":  # e.g. a TV that has been off since the server started: _require_volume refuses
            limits.append("volume: not known yet where this TV's sound goes (it reports that once it answers)")
        else:
            caps.append("volume")
        return caps, limits

    def _searchable(self, app: str) -> bool:
        """The app has a search link, is on the allow-list, and this TV has it installed."""
        app_id = SEARCH_LINKS[app][0]
        allowed = any(a.id == app_id for a in self.settings.apps.values())
        return allowed and isinstance(self.cache.apps.get(app_id), dict)

    def _search_limitation(self) -> str | None:
        """None: app_search works here. "": nothing to search on this TV (say nothing). Else why not."""
        if not any(self._searchable(app) for app in SEARCH_LINKS):
            return ""
        major = platform_major(self.tv.platform)
        if major is None:
            return "this TV's webOS version isn't known yet"
        if major < SEARCH_MIN_PLATFORM:  # ASSUMPTION W-YOUTUBE-SEARCH
            return (
                f"YouTube on webOS {self.tv.platform} ignores search links (seen on webOS 3.9); "
                "open it and use keys on its keyboard"
            )
        return None

    def snapshot(self) -> Status:
        caps, limits = self.capabilities()
        warnings: list[str] = []
        if self.moved_from:
            warnings.append(f"found at a new address (was {self.moved_from}); config.json was updated")
        return {
            "tv": self.name,
            "model": self.tv.model,
            "host": self.tv.host,
            "platform": self.tv.platform,
            "paired": keystore.get(self.tv.uuid) is not None,
            "needs_pairing": self.needs_pairing,
            "dry_run": self.settings.dry_run,
            "reachable": self.reachable,
            "stale": not self.reachable,
            "as_of": datetime.fromtimestamp(self.as_of, UTC).isoformat(timespec="seconds") if self.as_of else None,
            "error": self.error,
            "power": self.power(),
            "power_raw": clean(self.cache.power["state"], 32) if self.cache.power.get("state") else None,
            "foreground_app": self._foreground(),
            "input": self._input_label(),
            "now_playing": self._now_playing(),
            "volume": self.cache.volume,
            "muted": self.cache.muted,
            "sound_output": self.cache.sound_output,
            "volume_owner": self.volume_owner(),
            "volume_syncable": self.volume_syncable(),
            "capabilities": caps,
            "limitations": limits,
            "warnings": warnings,
        }

    # --- actions -----------------------------------------------------------------------
    def _require(self) -> CompatClient:
        if self.needs_pairing:
            raise WebOsError(f"{self.name} needs pairing: {self.error}")
        client = self.client
        if client is None or not client.is_connected() or not self.reachable:
            raise Unreachable(
                f"{self.name} isn't answering ({self.error or 'not connected yet'}). If it is off, "
                "set_power with state='on' wakes it."
            )
        return client

    def _require_awake(self) -> CompatClient:
        client = self._require()
        if self.power() == "standby":
            raise WebOsError(f"{self.name} is in standby. Turn it on first (set_power state='on').")
        return client

    async def _wait_for(self, condition: Callable[[], bool], timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not condition():
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def _call(self, fn: Callable[[CompatClient], Awaitable[Any]]) -> Any:
        """Send something to the TV. Every state change goes through here."""
        assert not self.settings.dry_run, "dry run must not send anything"
        client = self._require()
        try:
            return await fn(client)
        except WebOsTvServiceNotFoundError:
            raise
        except (WebOsTvCommandError, OSError, aiohttp.ClientError) as exc:
            raise WebOsError(f"{self.name} didn't accept that: {describe(exc)}") from exc

    async def power_on(self) -> Result:
        if self.reachable and self.power() in ("on", "screen_off"):
            return Result(f"{self.name} is already on", [], "unchanged")
        wait = self._power_bucket.take(1.0)
        if wait > 0:
            raise WebOsError(refusal(f"turn {self.name} on", wait, self.name))
            return Result(f"{self.name} is already on", [], "unchanged")
        if not self.tv.macs:
            raise WebOsError(
                f"No MAC address saved for {self.name}, so it can't be woken (Wake-on-LAN). Re-run pair while "
                "it is on, or pass pair --mac."
            )
        s = self.settings
        targets = [
            f"wol {wol.shown(mac)} -> {a}:{p}"
            for mac in self.tv.macs
            for a, p in wol.targets(self.tv.host, s.wol_broadcast, s.wol_port)
        ]
        if s.dry_run:
            return Result(f"wake {self.name} with Wake-on-LAN", targets, "dry_run")
        # ASSUMPTION W-WOL, W-TURNON-DEAD: a magic packet is the only way in
        try:
            sent = wol.send(self.tv.macs, self.tv.host, s.wol_broadcast, s.wol_port)
        except OSError as exc:
            raise WebOsError(f"Couldn't send the Wake-on-LAN packet: {exc}") from exc
        self._fast_until = time.monotonic() + self.wake_wait
        self.kick()
        t0 = time.monotonic()
        if await self._wait_for(lambda: self.reachable and self.power() == "on", self.wake_wait):
            return Result(f"{self.name} is on (awake after {time.monotonic() - t0:.0f} s)", sent)
        return Result(
            f"Sent Wake-on-LAN to {self.name}",
            sent,
            warnings=[
                f"unconfirmed: {self.name} didn't answer within {self.wake_wait:.0f} s. Check that its 'TV On With "
                "Mobile' / 'Turn on via Wi-Fi' setting is on (older sets may need Ethernet)."
            ],
        )

    async def power_off(self) -> Result:
        if not self.reachable:
            return Result(
                f"{self.name} isn't answering, so it is off or off the network",
                [],
                "unchanged",
                [f"not confirmed: {self.error}"] if self.error else [],
            )
        if self.power() == "standby":
            return Result(f"{self.name} is already off (standby)", [], "unchanged")
        wait = self._power_bucket.take(1.0)
        if wait > 0:
            raise WebOsError(refusal(f"turn {self.name} off", wait, self.name))
        sent = [f"ssap://{ep.POWER_OFF}"]
        if self.settings.dry_run:
            return Result(f"turn {self.name} off", sent, "dry_run")
        # ASSUMPTION W-OFF-GUARD: only sent to a TV that is on
        await self._call(lambda c: c.power_off())
        if await self._wait_for(lambda: not self.reachable or self.power() == "standby", self.confirm_wait):
            return Result(f"{self.name} is off", sent)
        return Result(f"Asked {self.name} to turn off", sent, warnings=["unconfirmed: it still reports being on"])

    async def set_screen(self, on: bool) -> Result:
        self._require_awake()
        if self.screen_unsupported:
            raise WebOsError(f"{self.name} has no screen-off command (some older webOS sets lack it).")
        if self.cache.power and self.power() == ("on" if on else "screen_off"):
            return Result(f"{self.name}'s screen is already {'on' if on else 'off'}", [], "unchanged")
        wait = self._power_bucket.take(1.0)
        if wait > 0:
            raise WebOsError(refusal(f"turn {self.name}'s screen {'on' if on else 'off'}", wait, self.name))
        uris = SCREEN_ON_URIS if on else SCREEN_OFF_URIS
        if self.settings.dry_run:
            return Result(f"turn {self.name}'s screen {'on' if on else 'off'}", [f"ssap://{uris[0]}"], "dry_run")
        sent: list[str] = []
        for uri in uris:  # ASSUMPTION W-SCREEN-OFF: webOS 5+ first, then webOS 4
            sent.append(f"ssap://{uri}")
            try:
                await self._call(functools.partial(_screen_request, uri=uri))
                break
            except WebOsTvServiceNotFoundError:
                continue
        else:
            self.screen_unsupported = True
            raise WebOsError(f"{self.name} has no screen-off command (some older webOS sets lack it).")
        want = "on" if on else "screen_off"
        if not self.cache.power or await self._wait_for(lambda: self.power() == want, 5.0):
            return Result(f"{self.name}'s screen is {'on' if on else 'off'}", sent)
        return Result(f"Asked {self.name} to turn its screen {'on' if on else 'off'}", sent, warnings=["unconfirmed"])

    # picture settings: read only -------------------------------------------------------
    async def get_picture(self) -> Picture:
        """Not through _call: that is for changes (it refuses in a dry run), and this changes nothing."""
        client = self._require_awake()  # never wakes the TV to read it
        try:
            values = await self._read_picture(client)
        except TimeoutError as exc:
            raise WebOsError(
                f"{self.name} didn't answer in time while its picture settings were being read. Try again."
            ) from exc
        except OSError as exc:  # compat.ConnectionLost, or the socket under it
            raise WebOsError(
                f"The connection to {self.name} was lost while its picture settings were being read. Try again."
            ) from exc
        mode = clean(values["pictureMode"]) if "pictureMode" in values else None
        return {
            "tv": self.name,
            "foreground_app": self._foreground(),
            "input": self._input_label(),
            "picture_mode": mode or None,
            "signal": picture.signal(mode),
            "settings": {k: _picture_value(k, v) for k, v in values.items() if k != "pictureMode"},
            "unavailable": [k for k in picture.ALL_KEYS if k not in values],
        }

    async def _read_picture(self, client: CompatClient) -> dict[str, Any]:
        """The raw values of the keys this TV answers.

        TimeoutError and OSError go straight through, from any request: nothing is remembered until
        every question has had an answer, so a failure partway can't leave a short key list behind.
        """
        refused: list[Refused] = []

        async def read(keys: tuple[str, ...], current_app: bool = False) -> dict[str, Any] | None:
            payload = picture.request_payload(keys, current_app)
            try:
                reply = await ask(client, picture.URI, payload, self.request_timeout)
            except Refused as exc:
                refused.append(exc)
                return None
            settings = reply.get("settings")
            if not isinstance(settings, dict):
                return {}
            return {k: settings[k] for k in keys if settings.get(k) is not None}

        def context(values: dict[str, Any]) -> tuple[str | None, picture.Signal | None]:
            return self.cache.app_id, picture.signal(clean(values.get("pictureMode") or ""))

        works: tuple[str, ...] | None = self.picture_keys
        values = await read(works or picture.LIST_KEYS)
        if works and values is not None and context(values) != self._picture_learned_in:
            # Another app, input or kind of signal: a key refused then may work now (hdrDynamicToneMapping
            # in HDR, say), and the short list would go on hiding it. Start from the whole list again.
            works, values = None, await read(picture.LIST_KEYS)
        if values is None:  # ASSUMPTION W-PICTURE-ALL-OR-NOTHING: find out which it is, one at a time
            refused.clear()  # what counts from here is what each key gets
            values = {}
            for key in picture.LIST_KEYS:
                values |= await read((key,)) or {}
            works = tuple(values) or None
        # ASSUMPTION W-TRUMOTION-APP: kept per app, so only found when asked for the current one
        values |= await read((picture.MOTION_KEY,), current_app=True) or {}

        if not values and refused:
            if all(r.denied for r in refused):
                self.picture_keys = None
                self.picture_unshared = True
                raise WebOsError(
                    f"{self.name} doesn't share its picture settings (it answered {clean(refused[0].error)!r}). "
                    "Its own picture menu is the only place to see them."
                )
            raise WebOsError(
                f"{self.name} refused every picture setting it was asked for ({clean(refused[0].error, 120)!r})."
            )
        self.picture_keys, self._picture_learned_in = works, context(values)
        self.picture_unshared = False
        return values

    # sources: allow-listed apps the TV has installed, and its HDMI inputs ---------------
    def sources(self) -> list[dict[str, Any]]:
        self._require()
        out: list[dict[str, Any]] = []
        for friendly, app in sorted(self.settings.apps.items()):
            installed = self.cache.apps.get(app.id)
            if isinstance(installed, dict):  # ASSUMPTION W-APP-IDS: only ids the TV lists
                out.append(
                    {"kind": "app", "name": friendly, "id": app.id, "title": clean(installed.get("title") or app.title)}
                )
        for inp in self.cache.inputs.values():
            if isinstance(inp, dict) and inp.get("id"):
                out.append(
                    {
                        "kind": "input",
                        "name": clean(inp.get("label") or inp["id"]),
                        "id": clean(inp["id"], 32),
                        "connected": inp.get("connected"),
                    }
                )
        return out

    def _resolve_source(self, ref: str) -> tuple[str, str, str]:
        """(kind, id to send, appId that will be in front). Never guesses between matches."""
        key = name_key(ref)
        matches: dict[tuple[str, str], tuple[str, str, str]] = {}
        for friendly, app in self.settings.apps.items():
            installed = self.cache.apps.get(app.id)
            if not isinstance(installed, dict):
                continue
            words = {friendly, app.id, app.title, str(installed.get("title") or "")}
            if key in {name_key(w) for w in words if w}:
                matches[("app", app.id)] = ("app", app.id, app.id)
        for app_id, inp in self.cache.inputs.items():
            if not isinstance(inp, dict) or not inp.get("id"):
                continue
            words = {str(inp["id"]), str(inp.get("label") or ""), str(app_id)}
            if key in {name_key(w) for w in words if w}:
                matches[("input", inp["id"])] = ("input", str(inp["id"]), str(app_id))
        if len(matches) == 1:
            return next(iter(matches.values()))
        listing = ", ".join(f"{s['name']} ({s['kind']})" for s in self.sources())
        if not matches:
            candidates = [s["name"] for s in self.sources()]
            msg = unknown_with_suggestions(
                f"Sources on {self.name}", clean(ref), candidates, fallback=f"Sources: {listing}."
            )
            raise WebOsError(msg)
        both = ", ".join(f"{k} {i}" for k, i in matches)
        raise WebOsError(f"{clean(ref)!r} matches several sources on {self.name} ({both}). Say which one.")

    async def select_source(self, ref: str) -> Result:
        self._require_awake()
        kind, ident, front = self._resolve_source(ref)
        label = self._app_title(front) or ident
        if self.cache.app_id == front:
            return Result(f"{label} is already in front on {self.name}", [], "unchanged")
        sent = [f"ssap://{ep.LAUNCH} {ident}" if kind == "app" else f"ssap://{ep.SET_INPUT} {ident}"]
        if self.settings.dry_run:
            return Result(f"switch {self.name} to {label}", sent, "dry_run")
        if kind == "app":
            await self._call(lambda c: c.launch_app(ident))
        else:
            await self._call(lambda c: c.set_input(ident))  # ASSUMPTION W-INPUT-IDS
        if await self._wait_for(lambda: self.cache.app_id == front, self.confirm_wait):
            return Result(f"{label} is in front on {self.name}", sent)
        showing = self._app_title(self.cache.app_id) or "something else"
        raise WebOsError(f"Sent the switch to {label}, but {self.name} still shows {showing}.")

    async def send_key(self, key: str, repeat: int) -> Result:
        wait = self._key_bucket.take(float(repeat))
        if wait > 0:
            raise WebOsError(refusal(f"press {key} x{repeat} on {self.name}", wait, self.name))
        client = self._require_awake()
        if client.buttons_denied:
            raise WebOsError(f"{self.name} refused the button socket, so keys don't work. media_control still does.")
        sent = [f"button {key}"] * repeat
        if self.settings.dry_run:
            return Result(f"press {key} x{repeat} on {self.name}", sent, "dry_run")
        for i in range(repeat):  # ASSUMPTION W-KEYS
            await self._call(lambda c: c.button(key))
            if i + 1 < repeat:
                await asyncio.sleep(0.15)
        return Result(f"Pressed {key} x{repeat} on {self.name}", sent)

    async def media_control(self, action: str) -> Result:
        self._require_awake()
        uri = MEDIA_ACTIONS[action]
        sent = [f"ssap://{uri}"]
        if self.settings.dry_run:
            return Result(f"{action} on {self.name}", sent, "dry_run")
        await self._call(lambda c: c.request(uri))  # ASSUMPTION W-MEDIA-CONTROLS
        return Result(f"Sent {action} to {self.name}", sent)

    # --- text input ----------------------------------------------------------------------
    # Each text action subscribes to registerRemoteKeyboard for its own duration only, rather than for
    # the life of the connection: the subscription is how the TV says whether a field has focus, and
    # holding it open permanently would make this server a registered remote keyboard all the time,
    # which nothing here needs (and whose effect on the TV's own on-screen keyboard nobody has checked).
    @contextlib.asynccontextmanager
    async def _keyboard(self) -> AsyncIterator[_Keyboard]:
        kb = _Keyboard()
        try:
            await self._call(lambda c: c.subscribe(kb.on_push, IME_KEYBOARD))  # ASSUMPTION W-IME-FOCUS
        except WebOsTvServiceNotFoundError as exc:
            self.ime_unsupported = True
            raise WebOsError(
                f"{self.name} has no text input service. Walk the on-screen keyboard with webos_send_key."
            ) from exc
        try:
            yield kb
        finally:
            client = self.client
            if client is not None:
                with contextlib.suppress(KeyError, WebOsTvCommandError, OSError, aiohttp.ClientError):
                    await client.unsubscribe(IME_KEYBOARD)

    def _require_field(self, kb: _Keyboard) -> None:
        if not kb.focused:
            app_id = self.cache.app_id
            front = self._app_title(app_id) or app_id or "the current screen"
            if app_id == HOME_APP:
                front = "the home screen"
            raise WebOsError(
                f"No text field has focus on {self.name} ({front} is in front), so nothing would be typed. "
                "Apps that draw their own keyboard, like YouTube and Netflix, never have one: for YouTube use "
                "webos_search_app; otherwise move to the field with webos_send_key, or type on the app's "
                "keyboard with webos_send_key (arrows and ENTER)."
            )
        has_length = kb.length is not None
        if self.ime_reports_length is None or has_length:
            self.ime_reports_length = has_length

    def _take_text_token(self, what: str) -> None:
        wait = self._key_bucket.take(1.0)  # typing shares the keys' budget: both drive the UI
        if wait > 0:
            raise WebOsError(refusal(what, wait, self.name))

    async def _confirm_length(self, kb: _Keyboard, before: int | None, expected: int | None) -> list[str]:
        """Wait for the TV to report the field's new length (ASSUMPTION W-IME-LENGTH)."""
        if before is None or expected is None:
            return ["unconfirmed: this TV doesn't report what the field holds; check the screen"]
        if await self._wait_for(lambda: kb.length == expected, self.ime_wait):
            return []
        now = kb.length
        if now is None or now == before:
            return ["unconfirmed: the field didn't report a change"]
        return [f"the field now holds {now} characters (expected {expected}); check the screen"]

    async def insert_text(self, text: str, replace: bool) -> Result:
        text = checked_text(text, MAX_TEXT)
        self._require_awake()
        self._take_text_token(f"type into {self.name}")
        sent = [f"ssap://{IME_INSERT} {text!r}" + (" replace" if replace else "")]
        what = f"{'replace the focused field with' if replace else 'type'} {text!r} on {self.name}"
        if self.settings.dry_run:
            return Result(what, sent, "dry_run", [UNCHECKED_FOCUS])
        async with self._keyboard() as kb:
            self._require_field(kb)
            before = kb.length
            payload = {"text": text, "replace": replace}
            await self._call(lambda c: c.request(IME_INSERT, payload))  # ASSUMPTION W-IME-TEXT
            # replace: the whole field (seen: "hel world" + "lofi beats" -> 10 characters)
            expected = len(text) if replace else (before + len(text) if before is not None else None)
            warnings = await self._confirm_length(kb, before, expected)
        verb = "Replaced the field's text with" if replace else "Typed"
        return Result(f"{verb} {text!r} on {self.name}", sent, warnings=warnings)

    async def delete_text(self, count: int) -> Result:
        self._require_awake()
        self._take_text_token(f"delete text on {self.name}")
        sent = [f"ssap://{IME_DELETE} {count}"]
        if self.settings.dry_run:
            return Result(f"delete {count} character(s) on {self.name}", sent, "dry_run", [UNCHECKED_FOCUS])
        async with self._keyboard() as kb:
            self._require_field(kb)
            before = kb.length
            if before == 0:
                return Result(f"The focused field on {self.name} is already empty", [], "unchanged")
            await self._call(lambda c: c.request(IME_DELETE, {"count": count}))  # ASSUMPTION W-IME-TEXT
            expected = max(0, before - count) if before is not None else None
            warnings = await self._confirm_length(kb, before, expected)
        return Result(f"Deleted {count} character(s) before the cursor on {self.name}", sent, warnings=warnings)

    async def submit_text(self) -> Result:
        self._require_awake()
        self._take_text_token(f"press Enter on {self.name}")
        sent = [f"ssap://{IME_ENTER}"]
        if self.settings.dry_run:
            return Result(f"submit the focused text field on {self.name}", sent, "dry_run", [UNCHECKED_FOCUS])
        async with self._keyboard() as kb:
            self._require_field(kb)
            await self._call(lambda c: c.request(IME_ENTER))  # ASSUMPTION W-IME-TEXT
            # The field gives up focus once its search runs (all three TVs pushed {"focus": false})
            done = await self._wait_for(lambda: not kb.focused, self.ime_wait)
        warnings = [] if done else ["unconfirmed: the field still has focus"]
        return Result(f"Submitted the text field on {self.name}", sent, warnings=warnings)

    async def search_app(self, app: str, query: str) -> Result:
        query = checked_text(query, MAX_QUERY, "query")
        self._require_awake()
        app_id, template = SEARCH_LINKS[app]
        title = self._app_title(app_id) or app
        if not any(a.id == app_id for a in self.settings.apps.values()):
            raise WebOsError(f"{title} isn't on the app allow-list (`mcp-server-webos apps` adds it).")
        if not self._searchable(app):
            raise WebOsError(f"{title} isn't installed on {self.name}.")
        why_not = self._search_limitation()
        if why_not:
            raise WebOsError(f"Can't search {title} on {self.name}: {why_not}.")
        self._take_text_token(f"search {title} on {self.name}")
        target = template.format(query=quote(query, safe=""))
        sent = [f"ssap://{ep.LAUNCH} {app_id} contentTarget={target}"]
        if self.settings.dry_run:
            return Result(f"open {title}'s search for {query!r} on {self.name}", sent, "dry_run")
        # ASSUMPTION W-YOUTUBE-SEARCH: the TV answers returnValue true whether or not the app acts on it
        await self._call(lambda c: c.launch_app_with_params(app_id, {"contentTarget": target}))
        if await self._wait_for(lambda: self.cache.app_id == app_id, self.confirm_wait):
            return Result(f"Opened {title}'s search for {query!r} on {self.name}", sent)
        showing = self._app_title(self.cache.app_id) or "something else"
        raise WebOsError(f"Sent the search to {title}, but {self.name} still shows {showing}.")

    def _require_volume(self) -> None:
        owner = self.volume_owner()
        if owner == "external":
            raise WebOsError(
                f"Volume on {self.name} belongs to the receiver (sound output {self.cache.sound_output}). Use the "
                "receiver's server: going through the TV would bypass its volume caps. (To let this TV set it, "
                'set "volume_owner": "tv" for it in config.json.)'
            )
        if owner == "unknown":
            raise WebOsError(f"{self.name} hasn't said where its sound goes yet; try again in a moment.")

    async def set_volume(self, level: int) -> Result:
        self._require_awake()
        self._require_volume()
        warnings: list[str] = []
        if level > self.tv.max_volume:
            warnings.append(f"capped at {self.tv.max_volume} (max_volume for {self.name})")
            level = self.tv.max_volume
        if self.cache.volume == level:
            return Result(f"{self.name}'s volume is already {level}", [], "unchanged", warnings)
        sent = [f"ssap://{ep.SET_VOLUME} {level}"]
        if self.settings.dry_run:
            return Result(f"set {self.name}'s volume to {level}", sent, "dry_run", warnings)
        await self._call(lambda c: c.set_volume(level))
        if not await self._wait_for(lambda: self.cache.volume == level, 5.0):
            warnings.append("unconfirmed: the TV hasn't reported the new level")
        return Result(f"{self.name}'s volume is {level}", sent, warnings=warnings)

    async def set_mute(self, muted: bool) -> Result:
        self._require_awake()
        self._require_volume()
        word = "muted" if muted else "unmuted"
        if self.cache.muted is muted:
            return Result(f"{self.name} is already {word}", [], "unchanged")
        sent = [f"ssap://{ep.SET_MUTE} {str(muted).lower()}"]
        if self.settings.dry_run:
            return Result(f"{word[:-1]} {self.name}", sent, "dry_run")
        await self._call(lambda c: c.set_mute(muted))
        await self._wait_for(lambda: self.cache.muted is muted, 5.0)
        return Result(f"{self.name} is {word}", sent)


async def _screen_request(client: CompatClient, uri: str) -> Any:
    return await client.request(uri, dict(SCREEN_PAYLOAD))
