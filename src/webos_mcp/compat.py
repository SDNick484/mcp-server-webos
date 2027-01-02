"""Every place this server depends on aiowebostv's internals, in one file.

aiowebostv is the right library (Home Assistant's, with a large install base
behind it), but three of its behaviors would hurt here, and only the first has a
public switch:

1. **The manifest.** aiowebostv 2.x registers with LG's old signed manifest
   first and falls back to the unsigned one when the TV refuses it. This server
   sends only the unsigned one (``signed_manifest = False``), the same one
   aiowebostv 0.10.0 sent and all three TVs were paired with (ASSUMPTION
   W-MANIFEST). The signed one would give the client key permissions nothing here uses
   (WRITE_SETTINGS, READ_UPDATE_INFO), to a key that was paired without them
   too, and webOS 26 answers it with "403 Pairing rejected: blacklisted
   certificate detected" (ASSUMPTION W-SIGNED-403). The library's retry lives in
   the method replaced below, so here that 403 would read as a lost pairing.
2. **Registration.** When the TV doesn't know our key it shows the pairing
   dialog (ASSUMPTION W-STALE-KEY), and the library then waits up to 130 s with
   the dialog on screen, for someone to accept it. That is right for pairing and
   wrong for a server that reconnects on a timer: it would put the dialog on the
   TV again and again, forever. ``CompatClient._check_registration`` replaces it:
     - with a stored key, a PROMPT means the key isn't accepted: after a short
       grace (in case "registered" follows at once, W-REGISTERED-DIRECT) it
       raises ``KeyNotAccepted`` and the connection closes, which should take
       the dialog down with it (W-PROMPT-DISMISS). A connection that closes
       during the grace means the same: the dialog was shown, so a retry would
       show it again. ``prompt_open`` says so to a caller whose own timeout or
       cancellation cut the attempt short;
     - `pair` passes ``pair_timeout`` and waits for someone to accept;
     - a registration the TV refuses before any dialog, when no key was sent
       (`pair`), is ``PairingRefused``, with the TV's own error text. With a
       stored key it is ``RegistrationRefused``, a failed attempt to be made
       again: a TV that is still starting can refuse a good key (ASSUMPTION
       W-REG-BOOTING), and no dialog has been shown;
     - before any key is sent, the TV's hello must carry the deviceUUID we
       paired with (``WrongDevice``), so a key never goes to another device
       that took over the address. Any device can repeat a deviceUUID, so when
       `pair` saved the TV's TLS certificate the connection must show that same
       certificate too (``WrongCertificate``). That also covers the library's
       fall back from wss:// to ws://: a TV paired over TLS never gets its key in
       the clear. A TV with only plain port 3000 has no certificate, and only the
       deviceUUID is checked.
3. **The pointer socket.** connect() opens the button socket unconditionally,
   so a TV that refuses it (401) fails the whole connection: status, power
   off, everything (ASSUMPTION W-INPUT-SOCKET). ``_create_input_ws`` turns a
   permission refusal into a stand-in socket that never ends (so the main
   connection stays up) and makes button presses fail with a clear error.

Two things need no override, only reading the library's errors correctly:

4. **A failed connect.** connect() raises WebOsTvPairError (ours above are
   subclasses) or WebOsTvConnectionError, whose text holds the TV's address and
   an aiohttp repr. ``describe`` gives our own words for it, from the type of its
   ``__cause__``; the library's text never goes to the model.
5. **A failed request.** request() raises WebOsTvCommandError (or a subclass)
   when the TV says no, when nothing comes back in time, and when there is no
   connection or it drops. ``ask`` turns these into three answers a caller can
   act on: a refusal may be remembered, silence and a lost connection must not be.

What aiowebostv 2.0 retired from this file: a close before the hello
(W-HELLO-1008) is a WebOsTvConnectionError and no longer aiohttp's
WSMessageTypeError (upstream #815, #824), and a connection that drops while a
request waits raises WebOsTvCommandError and no longer CancelledError (#809, #817).

The overrides are of private methods, and they use a third one
(``_receive_handshake_msg``, which turns a closed or malformed handshake into a
WebOsTvConnectionError). pyproject pins aiowebostv to one minor version, and
tests/test_compat.py checks the internals these rely on, so a new release
that moves them fails CI instead of failing at a user's TV. The proper fix is
upstream (options to make the pointer socket optional, and to not wait on a
dialog when there is a stored key); this file shrinks when that lands.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

import aiohttp
from aiohttp import ClientWebSocketResponse
from aiowebostv import WebOsClient
from aiowebostv import webos_client as _wc
from aiowebostv.exceptions import (
    WebOsTvCommandError,
    WebOsTvCommandTimeoutError,
    WebOsTvConnectionError,
    WebOsTvPairError,
    WebOsTvRegistrationError,
    WebOsTvResponseTypeError,
    WebOsTvServiceNotFoundError,
)

# Everything connect() raises, plus what our own asyncio.timeout around it does
CONNECT_ERRORS: tuple[type[Exception], ...] = (WebOsTvPairError, WebOsTvConnectionError, TimeoutError)

NO_ANSWER = "no answer (off, asleep, or off the network)"


class PairingRefused(WebOsTvPairError):
    """The TV answered a registration that had no key with an error, before any dialog."""


class RegistrationRefused(WebOsTvRegistrationError):
    """The TV answered a registration that had a stored key with an error, before any dialog. Transient.

    A subclass of the library's error so describe() can tell ours, whose text is only what the TV said,
    from one the library worded itself.
    """


class KeyNotAccepted(WebOsTvPairError):
    """The TV doesn't know our key: it wanted to show the pairing dialog."""


class WrongDevice(WebOsTvPairError):
    """Something answers at the address, but it isn't the TV we paired with."""


class WrongCertificate(WrongDevice):
    """It gives our TV's identity, but not the TLS certificate that TV showed at pairing."""


def _fingerprint(ws: ClientWebSocketResponse | None) -> str | None:
    """SHA-256 of the certificate on a connection, or None on plain port 3000."""
    ssl_object = ws.get_extra_info("ssl_object") if ws is not None else None
    der = ssl_object.getpeercert(binary_form=True) if ssl_object is not None else None
    return hashlib.sha256(der).hexdigest() if der else None


class _NoInputSocket:
    """Stands in for the pointer socket a TV refused.

    aiowebostv reads the input socket in a task and closes the whole
    connection when that task ends, so this never ends until closed.
    """

    def __init__(self) -> None:
        self._closed = asyncio.Event()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def __aiter__(self) -> _NoInputSocket:
        return self

    async def __anext__(self) -> Any:
        await self._closed.wait()
        raise StopAsyncIteration

    async def close(self) -> bool:
        self._closed.set()
        return True

    async def send_str(self, data: str) -> None:
        raise WebOsTvCommandError("buttons are unavailable: this TV refused the pointer socket")


def _permission_error(exc: WebOsTvResponseTypeError) -> bool:
    response = exc.args[0] if exc.args else None
    text = response.get("error", "") if isinstance(response, dict) else str(response)
    return str(text).startswith("401")


class CompatClient(WebOsClient):
    """aiowebostv's WebOsClient, with the three changes described above.

    pair_timeout None: a stored key is expected to work, and a pairing
    dialog is a failure (KeyNotAccepted). A number: wait that long for
    someone to accept the dialog (used by `pair`).
    """

    def __init__(
        self,
        host: str,
        client_key: str | None = None,
        *,
        expected_uuid: str | None = None,
        expected_cert: str | None = None,
        pair_timeout: float | None = None,
        prompt_grace: float = 2.0,
        **kwargs: Any,
    ) -> None:
        super().__init__(host, client_key, **kwargs)
        self.signed_manifest = False  # ASSUMPTION W-SIGNED-403, W-MANIFEST; nothing we keep sets it back
        self.expected_uuid = expected_uuid
        self.expected_cert = expected_cert
        self.pair_timeout = pair_timeout
        self.prompt_grace = prompt_grace
        self.prompted = False  # the TV showed (or wanted to show) the pairing dialog
        self.prompt_open = False  # and hasn't said anything since
        self.buttons_denied = False

    async def _check_registration(self, ws: ClientWebSocketResponse) -> None:
        uuid = self.tv_info.hello.get("deviceUUID")
        if self.expected_uuid and uuid != self.expected_uuid:
            raise WrongDevice(f"the device at {self.host} reports a different identity than the paired TV")
        if self.expected_cert:  # ASSUMPTION W-TLS-CERT
            seen = _fingerprint(ws)
            if seen != self.expected_cert:
                # None: port 3001 didn't answer in time and the library fell back to port 3000
                shows = "a different TLS certificate than" if seen else "no TLS certificate (plain port 3000), unlike"
                raise WrongCertificate(
                    f"the device at {self.host} shows {shows} the paired TV, so no key was sent to it"
                )
        await ws.send_json(self.registration_msg())
        async with asyncio.timeout(_wc.RECEIVE_TIMEOUT):
            response = await self._receive_handshake_msg(ws)
        kind = response["type"]
        if kind == "error":
            said = str(response.get("error") or "no reason given")
            if self.client_key:  # ASSUMPTION W-REG-BOOTING: try again later; nothing was shown on the TV
                raise RegistrationRefused(said)
            raise PairingRefused(said)
        if kind == "response" and response["payload"].get("pairingType") == "PROMPT":
            self.prompted = self.prompt_open = True
            response = await self._after_prompt(ws)
            self.prompt_open = False
            kind = response["type"]
            if kind == "error":
                raise WebOsTvPairError(str(response.get("error") or "the pairing request was declined"))
        if kind == "registered":
            key = response["payload"].get("client-key")
            if isinstance(key, str) and key:
                self.client_key = key
        if not self.client_key:
            raise WebOsTvPairError("the TV didn't issue a client key")

    async def _after_prompt(self, ws: ClientWebSocketResponse) -> dict[str, Any]:
        """The TV's next message once its dialog is up. With a stored key, anything else is KeyNotAccepted."""
        wait = self.prompt_grace if self.pair_timeout is None else self.pair_timeout
        try:
            async with asyncio.timeout(wait):
                return await self._receive_handshake_msg(ws)
        except (TimeoutError, WebOsTvConnectionError) as exc:
            if self.pair_timeout is None:  # silent or closed: either way, trying again would show it again
                raise KeyNotAccepted("the TV doesn't accept the stored key and asked to pair again") from None
            if isinstance(exc, TimeoutError):
                raise WebOsTvPairError(f"nobody accepted the pairing request on the TV within {wait:.0f}s") from None
            raise

    async def _create_input_ws(self) -> ClientWebSocketResponse:
        try:
            return await super()._create_input_ws()
        except WebOsTvResponseTypeError as exc:
            if not _permission_error(exc):
                raise
            self.buttons_denied = True
            return _NoInputSocket()  # type: ignore[return-value]

    # --- public facts about the live connection ------------------------------------------
    def port(self) -> int | None:
        """Which port the main connection uses (3000 plain, 3001 TLS)."""
        conn = self.connection
        peer = conn.get_extra_info("peername") if conn is not None else None
        return int(peer[1]) if peer else None

    def cert_sha256(self) -> str | None:
        """SHA-256 of the TV's TLS certificate, or None on plain port 3000.

        aiowebostv connects with verification off (the certificate is self-signed),
        but the certificate is still on the connection, and the handshake proves the
        TV holds its key. `pair` saves this; later connections compare it before
        sending the client key (_check_registration). ASSUMPTION W-TLS-CERT.
        """
        return _fingerprint(self.connection)


# --- what went wrong, in our words ----------------------------------------------------------
def describe(exc: BaseException) -> str:
    """Why a connect or a command failed, safe to show the model (item 4 above).

    WebOsTvConnectionError's text has the TV's address and an aiohttp repr in it, so it is classified by
    its cause and never quoted. A command's error is the TV's answer, and our pairing errors are our own text.
    RegistrationRefused is the exception among connection errors: we raise it, and its text is the TV's.
    """
    if isinstance(exc, RegistrationRefused):
        return f"the TV refused the registration ({_tv_said(str(exc))}); it may still be starting"
    if isinstance(exc, WebOsTvConnectionError):
        cause = exc.__cause__
        if cause is None:  # raised by the library itself while reading the handshake (ASSUMPTION W-HELLO-1008)
            return "the TV closed the connection, or sent something unexpected, before answering (still starting?)"
        if isinstance(cause, WebOsTvCommandTimeoutError):
            return NO_ANSWER
        if isinstance(cause, WebOsTvCommandError):
            return _refused_while_connecting(cause)
        exc = cause
    if isinstance(exc, TimeoutError):
        return NO_ANSWER
    if isinstance(exc, aiohttp.ClientConnectorError | ConnectionRefusedError):
        return "connection refused (off, or the control ports are closed)"
    if isinstance(exc, aiohttp.ClientError | OSError) or _send_failed(exc):
        return "the TV closed the connection before answering (still starting?)"
    if isinstance(exc, WebOsTvPairError | WebOsTvCommandError):
        return str(exc) or type(exc).__name__
    return f"the connection failed ({type(exc).__name__})"


def _send_failed(exc: BaseException) -> bool:
    """A command that never left: the socket was already closed, though the library hadn't noticed yet."""
    return isinstance(exc, WebOsTvCommandError) and isinstance(exc.__cause__, aiohttp.ClientError | ConnectionError)


def _refused_while_connecting(cause: WebOsTvCommandError) -> str:
    """The first requests of a session: the pointer socket and the subscriptions (ASSUMPTION W-SUBSCRIBE)."""
    response = cause.args[0] if cause.args else None
    if not isinstance(response, dict):
        return "the TV closed the connection, or refused a request, while connecting"
    return f"the TV refused a request while connecting ({_tv_said(str(response.get('error') or 'no reason given'))})"


def _tv_said(text: str) -> str:
    """The TV's own error text, as data: one line of printable characters, bounded."""
    return "".join(ch for ch in text if ch.isprintable())[:80]


# --- requests whose failure the caller has to tell apart ------------------------------------
class Refused(Exception):
    """The TV answered, and the answer was no."""

    def __init__(self, error: str) -> None:
        super().__init__(error)
        self.error = error
        # Permission refused, or no such service: nothing to do with which key was asked for
        self.denied = error.startswith(("401", "404"))


class ConnectionLost(ConnectionError):
    """The connection went away before the TV answered, which says nothing about the TV's settings."""


async def ask(client: CompatClient, uri: str, payload: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
    """One request, bounded by timeout. Raises Refused, TimeoutError or ConnectionLost (item 5 above)."""
    try:
        async with asyncio.timeout(timeout):
            return await client.request(uri, payload)
    except WebOsTvCommandTimeoutError as exc:
        raise TimeoutError(str(exc)) from exc
    except WebOsTvServiceNotFoundError as exc:
        raise Refused(str(exc)) from exc  # the library's text: "404 no such service or method"
    except WebOsTvResponseTypeError as exc:
        response = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
        raise Refused(str(response.get("error") or exc)) from exc
    except WebOsTvCommandError as exc:
        # Three ways to lose it: "Connection closed" while waiting and "Not connected" both leave no
        # connection; "Failed to send command" can come before the library has noticed, and has a cause.
        if client.connection is None or _send_failed(exc):
            raise ConnectionLost("the connection closed before the TV answered") from exc
        raise Refused(str(exc)) from exc  # e.g. returnValue false
