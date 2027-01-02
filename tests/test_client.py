"""TvClient against the simulated TVs: the supervisor, the state cache, and each action."""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from webos_mcp import client as client_module
from webos_mcp import keystore, picture, server, wol
from webos_mcp.client import TvClient, clean
from webos_mcp.compat import CompatClient
from webos_mcp.config import DEFAULT_APPS, Settings, TvSettings, load_settings
from webos_mcp.errors import Unreachable, WebOsError
from webos_mcp.probe import any_hello
from webos_mcp.sim.fake_tv import STILL_BOOTING, Faults

from .conftest import KEY, fast, fingerprint, no_power_state, no_screen_off, register, wait_until

pytestmark = pytest.mark.anyio


@pytest.fixture
async def running():
    """Start TvClients for configured TVs: ``c = await running("Family Room")``."""
    started: list[TvClient] = []

    async def start(name: str, **kwargs) -> TvClient:
        settings = load_settings()
        client = fast(TvClient(settings.tv(name), settings, **kwargs))
        await client.start()
        started.append(client)
        return client

    yield start
    for c in started:
        await c.stop()


async def connected(client: TvClient) -> TvClient:
    await wait_until(lambda: client.reachable and client.cache.sound_output is not None)
    return client


async def test_status_from_pushed_state(home, tvs, running):
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    s = c.snapshot()
    assert (s["tv"], s["power"], s["power_raw"], s["stale"], s["needs_pairing"]) == (
        "Family Room",
        "on",
        "Active",
        False,
        False,
    )
    assert s["input"] == "Onkyo" and s["foreground_app"] == {"id": "com.webos.app.hdmi1", "title": "Onkyo"}
    assert s["volume_owner"] == "external" and s["sound_output"] == "external_arc"  # ASSUMPTION W-SOUND-OUTPUT
    assert {"power_on", "power_off", "screen", "keys", "sources", "media_control"} <= set(s["capabilities"])
    assert any(lim.startswith("volume: belongs to the receiver") for lim in s["limitations"])


async def test_c7_reports_its_power_state(home, tvs, running):
    # ASSUMPTION W-C7-NO-POWERSTATE was wrong: the C7 answers getPowerState like the newer TVs
    tv = await tvs("c7")
    c = await connected(await running(register(tv)))
    s = c.snapshot()
    assert s["power"] == "on" and s["power_raw"] == "Active" and s["volume_owner"] == "tv"
    assert not any("inferred" in lim for lim in s["limitations"])


async def test_volume_is_not_offered_before_the_sound_output_is_known(home, tvs, running):
    # A TV that has been off since the server started: no sound output yet, so no volume (it may be the receiver's)
    tv = await tvs("g1")
    await tv.unplug()
    c = await running(register(tv))
    caps, limits = c.capabilities()
    assert c.volume_owner() == "unknown" and "volume" not in caps
    assert any(lim.startswith("volume: not known yet") for lim in limits)


async def test_tv_without_power_state(home, tvs, running):
    # ASSUMPTION W-C7-NO-POWERSTATE: an older set without getPowerState; power comes from the foreground app
    tv = await tvs("c7", faults=no_power_state())
    c = await connected(await running(register(tv)))
    s = c.snapshot()
    assert s["power"] == "on" and s["power_raw"] is None
    assert any("inferred from the foreground app" in lim for lim in s["limitations"])


async def test_a_close_before_the_hello_is_an_ordinary_retry(home, tvs, running, caplog):
    # ASSUMPTION W-HELLO-1008: the Office C5 did this; it used to reach the supervisor's catch-all (an ERROR and
    # a full poll interval) instead of being retried like any failed attempt
    tv = await tvs("c5-webos25", faults=Faults(close_before_hello=2))
    c = await connected(await running(register(tv)))
    assert c.reachable and tv.events("closed-at-hello") == [("closed-at-hello",)] * 2 and not c.needs_pairing
    assert not [r for r in caplog.records if "supervisor failed" in r.getMessage()]


async def test_unplugged_tv_goes_stale_and_keeps_its_last_values(home, tvs, running):
    tv = await tvs("c7")
    c = await connected(await running(register(tv)))
    await tv.unplug()
    await wait_until(lambda: not c.reachable)
    s = c.snapshot()
    assert (s["reachable"], s["stale"], s["power"]) == (False, True, "off")
    assert s["volume"] == 12 and s["as_of"] is not None and s["error"]
    with pytest.raises(Unreachable, match="set_power with state='on' wakes it"):
        await c.set_volume(10)


async def test_power_on_with_wake_on_lan(home, tvs, running):
    # ASSUMPTION W-WOL, W-WAKE-TIME
    tv = await tvs("c7")
    c = await connected(await running(register(tv)))
    await tv.unplug()
    await wait_until(lambda: not c.reachable)
    result = await c.power_on()
    assert result.outcome == "done" and "is on" in result.detail and not result.warnings
    assert result.sent[0].startswith(f"wol {wol.shown(tv.mac)} -> ") and tv.mac not in str(result.sent)
    assert tv.events("wol") and c.reachable
    again = await c.power_on()
    assert (again.outcome, again.sent) == ("unchanged", [])


async def test_power_on_unconfirmed(home, tvs, running):
    tv = await tvs("c7")
    register(tv)
    c = await connected(await running("Bedroom"))
    await tv.stop()  # gone for good: the packet reaches nobody
    await wait_until(lambda: not c.reachable)
    c.wake_wait = 0.3
    result = await c.power_on()
    assert result.outcome == "done" and result.warnings[0].startswith("unconfirmed")


async def test_power_off_standby_and_unchanged(home, tvs, running):
    # ASSUMPTION W-STANDBY-SOCKET, W-OFF-GUARD
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    result = await c.power_off()
    assert result.outcome == "done" and c.power() == "standby"
    await wait_until(lambda: tv.power == "Active Standby" and c.cache.power["state"] == "Active Standby")
    assert c.power() == "standby"
    assert (await c.power_off()).outcome == "unchanged"
    assert tv.requests.count("system/turnOff") == 1


async def test_power_off_when_the_socket_goes_away(home, tvs, running):
    tv = await tvs("c7")
    c = await connected(await running(register(tv)))
    assert (await c.power_off()).outcome == "done"
    await wait_until(lambda: c.power() == "off")
    # webOS 3.5: it went without ever reporting anything but "Active"
    assert {state for _, state in tv.events("power")} == {"Active"}


async def _pushed(c: TvClient, tv, state: str, processing: str | None = None) -> None:
    """The TV pushes a power state, and the client has it."""
    await tv._set_power(state, processing=processing)
    await wait_until(lambda: (c.cache.power.get("state"), c.cache.power.get("processing")) == (state, processing))


@pytest.mark.parametrize("state", ["Active", "Screen Saver"])
@pytest.mark.parametrize(
    ("processing", "power"),
    [
        ("Request Power Off", "standby"),
        ("Request Power Off Logo", "standby"),
        ("Request Active Standby", "standby"),
        ("Request Suspend", "standby"),
        ("Prepare Suspend", "standby"),
        ("Request Screen Saver", "on"),
        ("Screen On", "on"),
    ],
)
async def test_an_announced_shutdown_reads_as_standby(home, tvs, running, state, processing, power):
    # ASSUMPTION W-SHUTDOWN-PROCESSING
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    await _pushed(c, tv, state, processing)
    s = c.snapshot()
    assert (s["power"], s["power_raw"]) == (power, state)


async def test_an_aborted_shutdown_reads_as_on_again(home, tvs, running):
    # ASSUMPTION W-SHUTDOWN-PROCESSING
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    await _pushed(c, tv, "Active", "Request Active Standby")
    assert c.power() == "standby"
    await _pushed(c, tv, "Active")
    assert c.power() == "on"
    assert (await c.power_on()).outcome == "unchanged"


@pytest.mark.parametrize("profile", ["c7", "g1"])
async def test_power_off_is_confirmed_by_the_announcement(home, tvs, running, profile):
    # ASSUMPTION W-SHUTDOWN-PROCESSING, W-OFF-GUARD
    tv = await tvs(profile, shutdown_seconds=60)  # still announcing when the test ends
    c = await connected(await running(register(tv)))
    result = await c.power_off()
    assert result.outcome == "done" and not result.warnings and "is off" in result.detail
    # Confirmed while the connection is up and the TV still says "Active"; nothing drops or sends again
    assert c.reachable and c.client is not None and c.client.is_connected()
    assert (tv.power, c.power()) == ("Active", "standby")
    assert (await c.power_off()).outcome == "unchanged"
    with pytest.raises(WebOsError, match="in standby"):
        await c.send_key("HOME", 1)
    assert tv.requests.count("system/turnOff") == 1 and not tv.events("wol") and not tv.events("button")


async def test_power_on_during_a_shutdown_sends_a_wake(home, tvs, running):
    # ASSUMPTION W-SHUTDOWN-PROCESSING, W-WOL: "already on" would be wrong for a TV that is going down. What a
    # real TV does with a packet that arrives mid-shutdown isn't known, so the result must not claim it worked.
    tv = await tvs("g1", shutdown_seconds=60)
    c = await connected(await running(register(tv)))
    await c.power_off()
    c.wake_wait = 0.3
    result = await c.power_on()
    await wait_until(lambda: tv.events("wol"))
    assert result.sent and result.warnings[0].startswith("unconfirmed") and c.reachable


async def test_a_stale_key_never_loops_the_pairing_dialog(home, tvs, running):
    # ASSUMPTION W-STALE-KEY, W-KEY-SURVIVES
    tv = await tvs("g1", accept_after=60)
    register(tv)
    tv.keys.clear()  # the TV forgot us (reset, or a firmware update)
    c = await running("Family Room")
    await wait_until(lambda: c.needs_pairing)
    await asyncio.sleep(0.6)  # several poll intervals
    assert tv.events("prompt") == [("prompt",)]
    s = c.snapshot()
    assert s["needs_pairing"] and "no longer accepts the stored key" in s["error"] and "pair --host" in s["error"]
    with pytest.raises(WebOsError, match="needs pairing"):
        await c.set_volume(5)
    # `pair` writes a key the TV knows: the running client picks it up
    tv.pair_with("f" * 32)
    keystore.put(tv.profile.uuid, "f" * 32)
    await connected(c)
    assert not c.needs_pairing


async def test_a_tv_that_refuses_its_key_while_starting_is_tried_again(home, tvs, running, caplog):
    # ASSUMPTION W-REG-BOOTING
    tv = await tvs("c7", faults=Faults(refuse_known_key=1000))
    c = await running(register(tv))
    await wait_until(lambda: len(tv.events("register")) >= 3)
    assert not c.reachable and not c.needs_pairing
    assert f"refused the registration ({STILL_BOOTING})" in c.snapshot()["error"]
    with pytest.raises(Unreachable, match="400 prevent registering"):
        await c.set_volume(5)
    tv.faults.refuse_known_key = 0  # it has finished starting
    await connected(c)
    assert not c.needs_pairing and "needs pairing" not in caplog.text and tv.events("prompt") == []


@pytest.mark.parametrize("then", ["error after a prompt", "prompt"])
async def test_a_prompt_after_a_boot_refusal_still_ends_the_retries(home, tvs, running, monkeypatch, then):
    # ASSUMPTION W-REG-BOOTING, W-STALE-KEY: only a refusal that came before any dialog is retried
    tv = await tvs("g1", accept_after=60, faults=Faults(refuse_known_key=1))
    name = register(tv)
    answer = tv._register
    asked = []

    async def refuse_then_ask(ws, uid, payload):
        asked.append(uid)
        if len(asked) == 1:
            return await answer(ws, uid, payload)
        if then == "prompt":
            tv.keys.clear()
            return await answer(ws, uid, payload)
        await ws.send_json({"type": "response", "id": uid, "payload": {"pairingType": "PROMPT"}})
        await ws.send_json({"type": "error", "id": uid, "error": STILL_BOOTING, "payload": {}})
        return False

    monkeypatch.setattr(tv, "_register", refuse_then_ask)

    async def nobody(timeout):
        return []  # the SSDP search after a first failed attempt would take 3 s

    c = await running(name, finder=nobody)
    await wait_until(lambda: c.needs_pairing)
    await asyncio.sleep(0.6)  # several poll intervals
    assert len(asked) == 2


@pytest.mark.parametrize("how", ["timeout", "cancelled"])
async def test_an_attempt_cut_short_with_the_dialog_up_is_not_repeated(home, tvs, how):
    # ASSUMPTION W-STALE-KEY: get_status's short attempt can end inside the grace period after a PROMPT (a
    # silent port 3001 uses up most of it, W-WSS-ATTEMPT). Calling that "no answer" would show the dialog
    # again on the next attempt.
    tv = await tvs("g1", accept_after=60)
    register(tv)
    tv.keys.clear()
    settings = load_settings()
    c = fast(TvClient(settings.tv("Family Room"), settings))
    try:
        if how == "timeout":
            c.refresh_timeout = 1.0
            await c.refresh()
        else:
            call = asyncio.create_task(c.refresh())
            await wait_until(lambda: tv.events("prompt"))
            await asyncio.sleep(0.1)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        assert c.needs_pairing and "no longer accepts the stored key" in c.error
        await c.refresh()
        assert tv.events("prompt") == [("prompt",)]
    finally:
        await c.stop()


async def test_a_cancelled_attempt_leaves_no_connection_behind(home, tvs):
    # aiowebostv 2.x goes on connecting when the caller of connect() is cancelled
    tv = await tvs("c7")
    register(tv)
    tv.faults.slow = 0.2
    made = []

    def factory(*args, **kwargs):
        made.append(CompatClient(*args, **kwargs))
        return made[-1]

    settings = load_settings()
    c = fast(TvClient(settings.tv("Bedroom"), settings, client_factory=factory))
    call = asyncio.create_task(c.refresh())
    await wait_until(lambda: tv.events("connect"))
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not made[0].connect_task_active() and not made[0].is_connected()
    assert not c.reachable and not c.needs_pairing
    await wait_until(lambda: not tv._sockets)


async def test_a_pairing_from_port_3000_carries_over_to_tls(home, tvs, running):
    # ASSUMPTION W-TLS-UNPINNED: the G1. Nothing is adopted silently: `pair` is what saves a certificate
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    assert c.client.port() == 3001 and tv.events("prompt") == []
    assert c.tv.cert_sha256 is None and load_settings().tv("Family Room").cert_sha256 is None


async def test_a_pinned_tv_never_gets_its_key_over_the_plain_port(home, tvs):
    # ASSUMPTION W-TLS-CERT: port 3001 is silent (waking, or blocked), and the library falls back to 3000
    tv = await tvs("g1")
    name = register(tv, cert_sha256=fingerprint(tv))
    await tv._network_down()
    tv.faults.silent_3001 = True
    await tv._network_up()
    settings = load_settings()
    c = fast(TvClient(settings.tv(name), settings))
    assert not await c.connect_once(10.0)
    assert "no TLS certificate (plain port 3000)" in c.error and not c.needs_pairing
    assert tv.events("connect")[-1] == ("connect", 3000, "ws") and tv.events("register") == []


async def test_a_tv_whose_tls_port_is_silent_still_connects(home, tvs, running):
    # ASSUMPTION W-WSS-ATTEMPT
    tv = await tvs("c7", faults=Faults(silent_3001=True))
    c = await connected(await running(register(tv)))
    assert c.client.port() == 3000


@pytest.mark.parametrize("fault", ["off", "closes", "refuses", "silent"])
async def test_no_library_message_reaches_the_model(home, tvs, fault):
    # aiowebostv's connection errors name the address and quote aiohttp: "Failed to connect to ws://HOST:3000: ..."
    tv = await tvs("c5-webos25")
    name = register(tv)
    if fault == "off":
        await tv.unplug()
    elif fault == "closes":
        tv.faults.close_before_hello = 99
    elif fault == "refuses":
        tv.faults.deny = {"audio/getStatus": "500 Application error"}
    else:
        tv.faults.slow = 30.0
    settings = load_settings()
    c = fast(TvClient(settings.tv(name), settings))
    c.refresh_timeout = 1.0
    await c.refresh()
    said = c.snapshot()["error"]
    with pytest.raises(Unreachable) as exc:
        await c.set_volume(5)
    for text in (said, str(exc.value)):
        assert tv.host not in text and "://" not in text
        for word in ("Client", "Connector", "Failed to connect", "Timed out", "handshake", "{"):
            assert word not in text, text
    expected = {"off": "connection refused", "closes": "still starting", "refuses": "500 App", "silent": "no answer"}
    assert expected[fault] in said


async def test_a_pinned_tv_with_both_ports_open_is_found_again(home, tvs, running):
    # ASSUMPTION W-TLS-CERT: the certificate shows only on 3001, so the search has to ask there first
    g1, c7 = await tvs("g1"), await tvs("c7")
    register(g1, host=c7.host, cert_sha256=fingerprint(g1))

    async def finder(timeout):
        return [g1.host]

    c = await connected(await running("Family Room", finder=finder, prober=any_hello))
    assert c.tv.host == g1.host and c7.events("register") == []


async def test_not_paired_waits_quietly(home, tvs, running):
    tv = await tvs("g1")
    register(tv)
    keystore.path().unlink()
    c = await running("Family Room")
    await wait_until(lambda: c.needs_pairing)
    await asyncio.sleep(0.3)
    assert tv.events("register") == [] and "not paired" in c.snapshot()["error"]


async def test_key_never_goes_to_another_device_and_the_tv_is_found_again(home, tvs, running):
    # ASSUMPTION W-UUID-STABLE, W-SSDP: the G1 moved; the C7 now has its old address
    g1, c7 = await tvs("g1"), await tvs("c7")
    register(g1, host=c7.host)

    async def finder(timeout):
        return [c7.host, g1.host]

    c = await running("Family Room", finder=finder, prober=any_hello)
    await connected(c)
    assert c.tv.host == g1.host and c.moved_from == c7.host
    assert c7.events("register") == []  # the key never went to the C7
    saved = json.loads((home / "config.json").read_text())["tvs"][0]
    assert saved["host"] == g1.host
    assert "found at a new address" in c.snapshot()["warnings"][0]


async def test_platform_change_is_saved(home, tvs, running):
    # The C5 takes webOS 26 (ASSUMPTION W-HELLO-VERSION)
    tv = await tvs("c5-webos26")
    register(tv, platform="10.3.1")
    c = await connected(await running("Office"))
    assert c.tv.platform == "11.2.0" and load_settings().tv("Office").platform == "11.2.0"


async def test_the_key_waits_for_the_certificate_seen_at_pairing(home, tvs, running):
    # ASSUMPTION W-TLS-CERT
    tv = await tvs("c5-webos25")
    name = register(tv, cert_sha256="00" * 32)
    c = await running(name)
    await wait_until(lambda: "different TLS certificate" in (c.error or ""))
    assert "re-pair: `mcp-server-webos pair --host" in c.error and not c.reachable
    assert tv.events("register") == []  # no key, and so no dialog on the TV either
    # `pair` saves the new certificate: the running client picks it up
    register(tv, cert_sha256=fingerprint(tv))
    keystore.put(tv.profile.uuid, KEY)
    await connected(c)
    assert c.snapshot()["warnings"] == []


@pytest.mark.parametrize("found", ["c5-webos26", "c7"])  # another certificate; none at all (plain ws)
async def test_a_repeated_identity_without_the_certificate_is_not_adopted(home, tvs, running, found):
    # Any device can answer with the TV's deviceUUID, which the keyless hello gives to anyone
    tv, other = await tvs("c5-webos25"), await tvs(found)
    other.profile = dataclasses.replace(other.profile, uuid=tv.profile.uuid)
    pinned = fingerprint(tv)

    async def finder(timeout):
        return [other.host]

    c = await connected(await running(register(tv, cert_sha256=pinned), finder=finder, prober=any_hello))
    c.rediscover_after = 0.0
    await tv.unplug()
    await wait_until(lambda: not c.reachable)
    assert await c.rediscover() is None
    assert c.tv.host == tv.host and other.events("register") == []
    assert json.loads((home / "config.json").read_text())["tvs"][0]["host"] == tv.host


async def test_refresh_is_one_bounded_attempt(home, tvs, running):
    tv = await tvs("c7")
    c = await connected(await running(register(tv)))
    await tv.unplug()
    await wait_until(lambda: not c.reachable)
    c.poll_interval = 60.0  # the supervisor won't try again on its own soon
    await asyncio.sleep(0.3)
    tv.power = "Active"
    await tv._network_up()
    await c.refresh()
    assert c.reachable


async def test_sources_and_select(home, tvs, running):
    # ASSUMPTION W-APP-IDS, W-INPUT-IDS (on the C5, which reports now_playing; the G1 doesn't)
    tv = await tvs("c5-webos25")
    c = await connected(await running(register(tv)))
    sources = c.sources()
    apps = {s["name"] for s in sources if s["kind"] == "app"}
    assert "netflix" in apps and "Web Browser" not in str(sources)  # not allow-listed: never offered
    assert {s["name"] for s in sources if s["kind"] == "input"} == {"Onkyo", "HDMI 2", "Apple TV"}

    r = await c.select_source("Netflix")
    assert (r.outcome, tv.foreground) == ("done", "netflix")
    assert (await c.select_source("netflix")).outcome == "unchanged"
    assert c.snapshot()["now_playing"] == {"app": "netflix", "title": "Netflix", "play_state": "playing"}
    r = await c.select_source("onkyo")
    assert tv.foreground == "com.webos.app.hdmi1" and r.sent == ["ssap://tv/switchInput HDMI_1"]
    with pytest.raises(WebOsError, match="matches several sources"):
        await c.select_source("Apple TV")  # an app and an input label: never guess
    with pytest.raises(WebOsError, match="has no 'browser'"):
        await c.select_source("browser")


async def test_keys_and_media(home, tvs, running):
    # ASSUMPTION W-KEYS, W-MEDIA-CONTROLS
    tv = await tvs("c5-webos25")
    c = await connected(await running(register(tv)))
    r = await c.send_key("DOWN", 3)
    assert r.sent == ["button DOWN"] * 3
    await wait_until(lambda: len(tv.events("button")) == 3)
    await c.select_source("youtube")
    await c.media_control("pause")
    assert "media.controls/pause" in tv.requests
    await wait_until(lambda: c.snapshot()["now_playing"]["play_state"] == "paused")


async def test_no_now_playing_on_webos6(home, tvs, running):
    # ASSUMPTION W-NOW-PLAYING, W-SUBSCRIBE: the G1 answers 404 to the media subscription and still
    # connects; media controls still work, only the play state is never known
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    await c.select_source("netflix")
    await c.media_control("pause")
    assert "media.controls/pause" in tv.requests and tv.foreground == "netflix"
    assert c.snapshot()["now_playing"] is None and c.reachable


async def test_volume_belongs_to_the_receiver_on_external_outputs(home, tvs, running):
    # ASSUMPTION W-VOLUME-ARC
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    with pytest.raises(WebOsError, match="belongs to the receiver"):
        await c.set_volume(10)
    with pytest.raises(WebOsError, match="belongs to the receiver"):
        await c.set_mute(True)
    assert "audio/setVolume" not in tv.requests


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"volumeSyncable": True}, True),
        ({"volumeSyncable": False}, False),
        ({"supportvolume": True}, True),  # webOS 4.x
        ({"supportvolume": False}, False),
        ({}, None),
        ({"volumeSyncable": "true"}, None),
        ({"volumeSyncable": 1}, None),
        ({"supportvolume": None}, None),
    ],
)
async def test_volume_syncable_values(home, tvs, running, status, expected):
    # ASSUMPTION W-VOLUME-SYNCABLE: the C7's flat payload, with each key set in turn
    tv = await tvs("c7")
    tv.volume_extra = status
    c = await connected(await running(register(tv)))
    assert c.snapshot()["volume_syncable"] is expected


@pytest.mark.parametrize(("profile", "expected"), [("c7", None), ("g1", None), ("c5-webos25", False)])
async def test_volume_syncable_per_profile(home, tvs, running, profile, expected):
    tv = await tvs(profile)
    c = await connected(await running(register(tv)))
    assert c.snapshot()["volume_syncable"] is expected


async def test_volume_stays_refused_when_the_tv_says_it_is_syncable(home, tvs, running):
    tv = await tvs("c5-webos25")
    tv.volume_syncable = True
    c = await connected(await running(register(tv)))
    s = c.snapshot()
    assert s["volume_syncable"] is True and s["volume_owner"] == "external" and "volume" not in s["capabilities"]
    [limit] = [x for x in s["limitations"] if x.startswith("volume:")]
    assert "follows its volume" in limit and '"volume_owner": "tv"' in limit and "config.json" in limit
    with pytest.raises(WebOsError, match="belongs to the receiver"):
        await c.set_volume(10)
    with pytest.raises(WebOsError, match="belongs to the receiver"):
        await c.set_mute(True)
    assert "audio/setVolume" not in tv.requests and "audio/setMute" not in tv.requests
    assert c.tv.volume_owner == "auto"


async def test_volume_capped_on_tv_speakers(home, tvs, running):
    tv = await tvs("c7")
    c = await connected(await running(register(tv, max_volume=30)))
    r = await c.set_volume(80)
    assert tv.volume == 30 and r.warnings == ["capped at 30 (max_volume for Bedroom)"]
    assert (await c.set_volume(30)).outcome == "unchanged"
    assert (await c.set_mute(True)).outcome == "done" and tv.muted


async def test_volume_owner_override(home, tvs, running):
    tv = await tvs("g1")
    c = await connected(await running(register(tv, volume_owner="tv")))
    assert (await c.set_volume(20)).outcome == "done" and tv.volume == 20


async def test_screen(home, tvs, running):
    # ASSUMPTION W-SCREEN-OFF: "active" only, never "passive"
    g1, old = await tvs("g1"), await tvs("c7", faults=no_screen_off())  # a set without the endpoints
    c = await connected(await running(register(g1)))
    assert (await c.set_screen(False)).outcome == "done" and c.power() == "screen_off"
    assert (await c.set_screen(False)).outcome == "unchanged"
    assert (await c.set_screen(True)).outcome == "done" and g1.power == "Active"
    assert not g1.screen_unrecoverable
    assert all(p == {"standbyMode": "active"} for _, uri, p in g1.events("request") if "Screen" in uri)

    b = await connected(await running(register(old)))
    with pytest.raises(WebOsError, match="no screen-off command"):
        await b.set_screen(False)
    assert "screen: this TV has no screen-off command" in b.snapshot()["limitations"]


async def test_standby_refuses_actions_that_need_the_screen(home, tvs, running):
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    await c.power_off()
    with pytest.raises(WebOsError, match="in standby"):
        await c.select_source("netflix")


async def test_dry_run_sends_nothing(home, tvs, running, monkeypatch):
    monkeypatch.setenv("WEBOS_DRY_RUN", "1")
    tv = await tvs("c7")
    c = await connected(await running(register(tv)))
    before = list(tv.requests)
    for result in (
        await c.set_volume(20),
        await c.select_source("netflix"),
        await c.send_key("HOME", 1),
        await c.media_control("play"),
        await c.power_off(),
        await c.set_mute(True),
    ):
        assert result.outcome == "dry_run" and result.sent
    assert tv.requests == before and tv.events("button") == []


async def test_stop_is_bounded(home, tvs, running):
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    await asyncio.wait_for(c.stop(), 6)
    assert c.client is None


def test_clean_strings_from_the_tv():
    assert clean("Net\x00flix‮  Plus\n") == "Netflix Plus"
    assert len(clean("x" * 500)) == 64


# --- text input, against a stand-in SSAP client ----------------------------------------------
# The simulator tests in test_tools.py drive the real aiowebostv over a socket. These replace the
# connection with a stub, to pin down how TvClient reads registerRemoteKeyboard's replies
# (ASSUMPTION W-IME-FOCUS), including shapes the simulator doesn't produce.
class StubSsap:
    """Stands in for CompatClient: canned keyboard pushes, and a record of what was sent."""

    buttons_denied = False
    connection = object()

    def __init__(self, first: dict, after: list[dict] | None = None, missing: bool = False) -> None:
        self.first, self.after, self.missing = first, after or [], missing
        self.sent: list[tuple[str, dict | None]] = []
        self.unsubscribed: list[str] = []
        self._push = None

    def is_connected(self) -> bool:
        return True

    async def subscribe(self, callback, uri):
        from aiowebostv.exceptions import WebOsTvServiceNotFoundError

        if self.missing:
            raise WebOsTvServiceNotFoundError("404 no such service or method")
        self._push = callback
        await callback(self.first)  # aiowebostv runs the callback on the first reply before returning it
        return self.first

    async def unsubscribe(self, uri):
        self.unsubscribed.append(uri)

    async def request(self, uri, payload=None):
        self.sent.append((uri, payload))
        for p in self.after:  # what the TV pushes back after the change
            await self._push(p)
        return {"returnValue": True}


def stub_client(stub: StubSsap, platform: str = "6.5.3", dry_run: bool = False) -> TvClient:

    settings = Settings(tvs=(), apps=dict(DEFAULT_APPS), dry_run=dry_run)
    c = fast(TvClient(TvSettings("Den", "192.168.1.9", uuid="u", platform=platform), settings))
    c.ime_wait = 0.2
    c.client, c.reachable = stub, True  # type: ignore[assignment]
    c.cache.power, c.cache.is_on = {"state": "Active"}, True
    c.cache.app_id = "youtube.leanback.v4"
    c.cache.apps = {"youtube.leanback.v4": {"id": "youtube.leanback.v4", "title": "YouTube"}}
    return c


FOCUSED = {"currentWidget": {"focus": True, "cursorPosition": 0, "surroundingTextLength": 0}, "subscribed": True}


@pytest.mark.parametrize(
    "first",
    [
        {"subscribed": True},  # no currentWidget: the G1 in YouTube, the C7 and C5 on HDMI
        {"currentWidget": {"focus": False}, "subscribed": True},  # Netflix, YouTube on the C7 and C5
        {"currentWidget": {"contentType": "text"}, "subscribed": True},  # no focus key: not focused
    ],
)
async def test_stub_no_focus_means_refused_and_nothing_sent(first):
    stub = StubSsap(first)
    c = stub_client(stub)
    with pytest.raises(WebOsError, match="No text field has focus on Den \\(YouTube is in front\\)"):
        await c.insert_text("hello", replace=False)
    assert stub.sent == [] and stub.unsubscribed == ["com.webos.service.ime/registerRemoteKeyboard"]


async def test_stub_refusal_names_the_home_screen():
    # Not a launch point, so the app list has no title for it (seen on the C5, 2026-11-10)
    c = stub_client(StubSsap({"subscribed": True}))
    c.cache.app_id = "com.webos.app.home"
    with pytest.raises(WebOsError, match="No text field has focus on Den \\(the home screen is in front\\)"):
        await c.insert_text("hello", replace=False)


async def test_stub_confirms_by_length():
    pushed = {"currentWidget": {"focus": True, "surroundingTextLength": 5}, "focusChanged": True}
    stub = StubSsap(FOCUSED, after=[pushed])
    r = await stub_client(stub).insert_text("hello", replace=False)
    assert (r.outcome, r.warnings) == ("done", [])
    assert stub.sent == [("com.webos.service.ime/insertText", {"text": "hello", "replace": False})]


async def test_stub_warns_when_the_length_doesnt_change():
    r = await stub_client(StubSsap(FOCUSED)).insert_text("hello", replace=False)
    assert r.warnings == ["unconfirmed: the field didn't report a change"]


async def test_stub_tv_without_lengths_is_learned():
    # The C7: focus true, no surroundingTextLength (ASSUMPTION W-IME-LENGTH)
    c = stub_client(StubSsap({"currentWidget": {"focus": True, "hasSurroundingText": False}}), platform="3.9.3")
    r = await c.insert_text("hi", replace=True)
    assert r.warnings[0].startswith("unconfirmed: this TV doesn't report") and c.ime_reports_length is False
    assert any("sent unconfirmed" in lim for lim in c.capabilities()[1])


async def test_stub_submit_waits_for_focus_to_go():
    stub = StubSsap(FOCUSED, after=[{"currentWidget": {"focus": False}, "focusChanged": True}])
    r = await stub_client(stub).submit_text()
    assert r.warnings == [] and stub.sent == [("com.webos.service.ime/sendEnterKey", None)]
    r = await stub_client(StubSsap(FOCUSED)).submit_text()
    assert r.warnings == ["unconfirmed: the field still has focus"]


async def test_stub_delete_expects_a_shorter_field():
    focused = {"currentWidget": {"focus": True, "surroundingTextLength": 5}}
    stub = StubSsap(focused, after=[{"currentWidget": {"focus": True, "surroundingTextLength": 3}}])
    r = await stub_client(stub).delete_text(2)
    assert r.warnings == [] and stub.sent == [("com.webos.service.ime/deleteCharacters", {"count": 2})]


async def test_stub_no_ime_service():
    c = stub_client(StubSsap({}, missing=True))
    with pytest.raises(WebOsError, match="has no text input service"):
        await c.insert_text("hi", replace=False)
    caps, limits = c.capabilities()
    assert "text_input" not in caps and any(lim.startswith("text_input: this TV has no text input") for lim in limits)


async def test_stub_dry_run_sends_and_subscribes_to_nothing():
    stub = StubSsap(FOCUSED)
    c = stub_client(stub, dry_run=True)
    for r in (await c.insert_text("hi", False), await c.delete_text(1), await c.submit_text()):
        assert r.outcome == "dry_run" and r.warnings == ["not checked in a dry run: whether a text field has focus"]
    assert stub.sent == [] and stub._push is None


async def test_stub_text_checks():
    c = stub_client(StubSsap(FOCUSED))
    for bad, msg in (("  ", "empty"), ("a\tb", "U\\+0009"), ("x​y", "U\\+200B"), ("x" * 201, "limit is 200")):
        with pytest.raises(WebOsError, match=msg):
            await c.insert_text(bad, replace=False)


@pytest.mark.parametrize(("platform", "ok"), [("3.9.3", False), ("4.0.0", True), ("10.3.1", True), (None, False)])
async def test_stub_search_platform_gate(platform, ok):
    # ASSUMPTION W-YOUTUBE-SEARCH: webOS 3.x ignores the link; 4 and up is assumed to act on it
    c = stub_client(StubSsap({}), platform=platform)
    assert ("app_search" in c.capabilities()[0]) is ok


# --- picture settings -----------------------------------------------------------------
def asked(tv, since: int = 0) -> list[list[str]]:
    """The key lists this TV was asked for."""
    return [e[2]["keys"] for e in tv.events("request") if e[1] == picture.URI][since:]


@pytest.mark.parametrize(
    ("mode", "signal"),
    [
        ("cinema", "sdr"),
        ("filmMaker", "sdr"),
        ("expert1", "sdr"),
        ("hdrStandard", "hdr"),
        ("technicolorHdr", "hdr"),
        ("dolbyHdrCinema", "dolby_vision"),
        (None, None),
    ],
)
async def test_the_signal_comes_from_the_mode_name(home, tvs, running, mode, signal):
    # ASSUMPTION W-PICTURE-SIGNAL
    tv = await tvs("g1")
    if mode is None:
        del tv.picture["pictureMode"]
    else:
        tv.picture["pictureMode"] = mode
    c = await connected(await running(register(tv)))
    p = await c.get_picture()
    assert (p["picture_mode"], p["signal"]) == (mode, signal)


async def test_picture_values(home, tvs, running):
    tv = await tvs("g1")
    tv.picture |= {"contrast": "100", "tint": "-5", "gamma": "high2\x1b\n x", "sharpness": "auto"}
    c = await connected(await running(register(tv)))
    s = (await c.get_picture())["settings"]
    assert (s["backlight"], s["contrast"], s["tint"]) == (80, 100, -5)
    assert s["gamma"] == "high2 x" and s["sharpness"] == "auto"  # cleaned; not a number after all: as sent
    assert asked(tv) == [list(picture.LIST_KEYS), ["truMotionMode"]]
    assert tv.events("request")[-1][2]["current_app"] is True  # ASSUMPTION W-TRUMOTION-APP


async def test_a_refused_list_is_asked_one_key_at_a_time_and_remembered(home, tvs, running):
    # ASSUMPTION W-PICTURE-ALL-OR-NOTHING
    tv = await tvs("c7")
    del tv.picture["peakBrightness"], tv.picture["truMotionMode"]
    c = await connected(await running(register(tv)))
    p = await c.get_picture()
    assert p["unavailable"] == ["peakBrightness", "truMotionMode"] and p["settings"]["backlight"] == 80
    assert asked(tv) == [list(picture.LIST_KEYS), *([k] for k in picture.LIST_KEYS), ["truMotionMode"]]

    n = len(asked(tv))
    works = [k for k in picture.LIST_KEYS if k != "peakBrightness"]
    assert await c.get_picture() == p
    assert asked(tv, n) == [works, ["truMotionMode"]]

    # a remembered key that stops working is learned again, not an error for good
    del tv.picture["motionEyeCare"]
    again = await c.get_picture()
    assert again["unavailable"] == ["peakBrightness", "motionEyeCare", "truMotionMode"]
    assert c.picture_keys == tuple(k for k in works if k != "motionEyeCare")


@pytest.mark.parametrize("change", ["signal", "app"])
async def test_remembered_keys_are_not_carried_to_another_signal_or_app(home, tvs, running, change):
    # A server that first read the TV in SDR must not go on hiding a key that only HDR has
    tv = await tvs("g1")
    tone_mapping = tv.picture.pop("hdrDynamicToneMapping")
    c = await connected(await running(register(tv)))
    assert (await c.get_picture())["unavailable"] == ["hdrDynamicToneMapping"]
    assert "hdrDynamicToneMapping" not in c.picture_keys

    tv.picture["hdrDynamicToneMapping"] = tone_mapping
    if change == "signal":
        tv.picture["pictureMode"] = "hdrStandard"
    else:
        await tv._foreground("netflix")
        await wait_until(lambda: c.cache.app_id == "netflix")
    p = await c.get_picture()
    assert p["unavailable"] == [] and p["settings"]["hdrDynamicToneMapping"] == "on"
    assert c.picture_keys is None  # the whole list works here


async def test_remembered_keys_are_forgotten_on_a_new_connection(home, tvs, running):
    tv = await tvs("g1")
    tint = tv.picture.pop("tint")
    c = await connected(await running(register(tv)))
    assert (await c.get_picture())["unavailable"] == ["tint"]
    tv.picture["tint"] = tint  # as after a one-off error for this key
    old = c.client
    await old.disconnect()
    await wait_until(lambda: c.client is not None and c.client is not old and c.reachable)
    assert (await c.get_picture())["unavailable"] == []


async def test_a_key_left_out_of_the_reply_is_unavailable(home, tvs, running):
    tv = await tvs("g1")
    tv.picture_omits = {"tint"}
    c = await connected(await running(register(tv)))
    p = await c.get_picture()
    assert p["unavailable"] == ["tint"] and "tint" not in p["settings"] and c.picture_keys is None


@pytest.mark.parametrize("error", ["401 insufficient permissions", "404 no such service or method"])
async def test_a_tv_that_shares_no_picture_settings(home, tvs, running, error):
    # ASSUMPTION W-PICTURE-READ
    tv = await tvs("g1")
    tv.faults.deny = {picture.URI: error}
    c = await connected(await running(register(tv)))
    assert not any(lim.startswith("picture:") for lim in c.snapshot()["limitations"])
    with pytest.raises(WebOsError, match="doesn't share its picture settings"):
        await c.get_picture()
    assert c.picture_keys is None and any(lim.startswith("picture:") for lim in c.snapshot()["limitations"])
    tv.faults.deny = {}  # asked again next time, so a TV that starts sharing is picked up
    assert (await c.get_picture())["picture_mode"] == "cinema"
    assert not any(lim.startswith("picture:") for lim in c.snapshot()["limitations"])


async def test_every_key_refused_some_other_way_is_not_called_unshared(home, tvs, running):
    tv = await tvs("g1")
    tv.picture = {}
    c = await connected(await running(register(tv)))
    with pytest.raises(WebOsError, match="refused every picture setting"):
        await c.get_picture()
    assert not c.picture_unshared and c.picture_keys is None


@pytest.mark.parametrize("fault", ["drop", "timeout"])
async def test_a_failure_partway_through_one_key_at_a_time_is_not_remembered(home, tvs, running, monkeypatch, fault):
    tv = await tvs("g1")
    del tv.picture["peakBrightness"]
    c = await connected(await running(register(tv)))
    answer = tv._picture

    def fail_at_the_sixth_key(payload):
        if len(payload["keys"]) == 1 and len(asked(tv)) == 7:
            if fault == "drop":
                tv.faults.drop_after = 0  # this reply goes out, then the socket closes
            else:
                tv.faults.slow = 1.0  # the next request waits
        return answer(payload)

    monkeypatch.setattr(tv, "_picture", fail_at_the_sixth_key)
    c.request_timeout = 0.3
    old = c.client
    with pytest.raises(WebOsError, match="Try again"):
        await c.get_picture()
    assert c.picture_keys is None and not c.picture_unshared

    tv.faults.drop_after, tv.faults.slow = None, 0.0
    monkeypatch.setattr(tv, "_picture", answer)  # not undo(): that would drop the config directory too
    c.request_timeout = 5.0
    if fault == "drop":
        await wait_until(lambda: c.client is not None and c.client is not old and c.reachable)
    p = await c.get_picture()
    assert p["unavailable"] == ["peakBrightness"] and len(c.picture_keys) == len(picture.LIST_KEYS) - 1


async def test_picture_is_not_read_in_standby(home, tvs, running):
    tv = await tvs("g1")
    c = await connected(await running(register(tv)))
    await tv._set_power("Active Standby")
    await wait_until(lambda: c.power() == "standby")
    with pytest.raises(WebOsError, match="standby"):
        await c.get_picture()
    assert picture.URI not in tv.requests and not tv.events("wol")


async def test_picture_is_not_read_from_a_tv_that_is_off(home, tvs, running):
    tv = await tvs("c7")
    c = await connected(await running(register(tv)))
    await tv.unplug()
    await wait_until(lambda: not c.reachable)
    with pytest.raises(Unreachable):
        await c.get_picture()
    assert not tv.events("wol")


class HungSsap:
    """A connection whose disconnect never completes, as with a TV that stopped answering mid-shutdown."""

    def __init__(self) -> None:
        self.cancelled = False

    async def disconnect(self) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_lifespan_shutdown_stops_tvs_together_and_gives_up_on_a_hung_disconnect(home, monkeypatch):
    monkeypatch.setattr(client_module, "DISCONNECT_TIMEOUT", 0.5)
    tvs_ = tuple(TvSettings(n, f"192.0.2.{i}", uuid=n, platform="c5") for i, n in enumerate(("Den", "Office"), 1))
    settings = Settings(tvs=tvs_, apps=dict(DEFAULT_APPS), dry_run=True)
    monkeypatch.setattr(server, "load_settings", lambda: settings)

    async def idle(self) -> None:
        self._task = None

    monkeypatch.setattr(TvClient, "start", idle)
    hung = [HungSsap(), HungSsap()]
    loop = asyncio.get_running_loop()
    async with server.lifespan(server.mcp):
        for c, ssap in zip(server.registry().clients, hung, strict=True):
            c.client = ssap
        started = loop.time()
    assert loop.time() - started < 0.9  # one timeout, not one per TV
    await wait_until(lambda: all(s.cancelled for s in hung))
