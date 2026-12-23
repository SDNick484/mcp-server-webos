"""Every place this server depends on aiowebostv's internals, in one file.

aiowebostv is the right library (Home Assistant's, with a large install base
behind it), but two of its behaviors would hurt here, and neither has a
public switch:

1. **Registration.** When the TV doesn't know our key it shows the pairing
   dialog (ASSUMPTION W-STALE-KEY), and the library waits 10 s and then
   raises a bare TimeoutError, exactly what an unreachable TV produces. A
   server that reconnects on a timer would put that dialog on the TV every
   few seconds, forever. And when the TV refuses the registration outright
   (webOS 26's "403 Pairing rejected: blacklisted certificate detected",
   ASSUMPTION W-SIGNED-403), the library drops the TV's reason and says
   "Client key not set". ``CompatClient._check_registration`` replaces it:
     - the TV's own error text is raised (``PairingRefused``);
     - with a stored key, a PROMPT means the key isn't accepted: after a short
       grace (in case "registered" follows at once, W-REGISTERED-DIRECT) it
       raises ``KeyNotAccepted`` and the connection closes, which should take
       the dialog down with it (W-PROMPT-DISMISS);
     - `pair` passes ``pair_timeout`` and waits for someone to accept;
     - before any key is sent, the TV's hello must carry the deviceUUID we
       paired with (``WrongDevice``), so a key never goes to another device
       that took over the address. Any device can repeat a deviceUUID, so when
       `pair` saved the TV's TLS certificate the connection must show that same
       certificate too (``WrongCertificate``). A TV on plain port 3000 has none,
       and only the deviceUUID is checked.
2. **The pointer socket.** connect() opens the button socket unconditionally,
   so a TV that refuses it (401) fails the whole connection: status, power
   off, everything (ASSUMPTION W-INPUT-SOCKET). ``_create_input_ws`` turns a
   permission refusal into a stand-in socket that never ends (so the main
   connection stays up) and makes button presses fail with a clear error.
3. **A close before the hello.** A TV that is still starting can accept the
   WebSocket and close it at once (code 1008; ASSUMPTION W-HELLO-1008).
   ``_get_hello_info`` calls ``receive_json()`` without handling that, so
   aiohttp raises ``WSMessageTypeError``, a TypeError rather than an
   aiohttp.ClientError. ``HANDSHAKE_CLOSED`` names it, so callers treat it as
   an ordinary failed attempt instead of an unexpected exception.

4. **A failed request.** request() raises WebOsTvCommandError (or a subclass)
   when the TV says no, when nothing comes back in time, and when there is no
   connection; a connection that drops while it waits raises CancelledError
   instead, from the reply future the library cancels. ``ask`` turns these into
   three answers a caller can act on: a refusal may be remembered, silence and
   a lost connection must not be.

The first two are private methods. pyproject pins aiowebostv <0.11, and
tests/test_compat.py checks the internals these rely on, so a new release
that moves them fails CI instead of failing at a user's TV. The proper fix is
upstream (an option to make the pointer socket optional, and the TV's error
text in WebOsTvPairError); this file shrinks when that lands.
"""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any

import aiohttp
from aiohttp import ClientWebSocketResponse
from aiohttp.client_exceptions import WSMessageTypeError
from aiowebostv import WebOsClient
from aiowebostv import webos_client as _wc
from aiowebostv.exceptions import (
    WebOsTvCommandError,
    WebOsTvCommandTimeoutError,
    WebOsTvPairError,
    WebOsTvResponseTypeError,
    WebOsTvServiceNotFoundError,
)

# What connect() raises when the TV closes the socket before its hello (ASSUMPTION W-HELLO-1008)
HANDSHAKE_CLOSED: tuple[type[Exception], ...] = (WSMessageTypeError,)


class PairingRefused(WebOsTvPairError):
    """The TV answered the registration with an error, before any dialog."""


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
    """aiowebostv's WebOsClient, with the two changes described above.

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
        self.expected_uuid = expected_uuid
        self.expected_cert = expected_cert
        self.pair_timeout = pair_timeout
        self.prompt_grace = prompt_grace
        self.prompted = False  # the TV showed (or wanted to show) the pairing dialog
        self.buttons_denied = False

    async def _check_registration(self, ws: ClientWebSocketResponse) -> None:
        uuid = self.tv_info.hello.get("deviceUUID")
        if self.expected_uuid and uuid != self.expected_uuid:
            raise WrongDevice(f"the device at {self.host} reports a different identity than the paired TV")
        if self.expected_cert:  # ASSUMPTION W-TLS-CERT
            seen = _fingerprint(ws)
            if seen != self.expected_cert:
                shows = "a different TLS certificate than" if seen else "no TLS certificate, unlike"
                raise WrongCertificate(
                    f"the device at {self.host} shows {shows} the paired TV, so no key was sent to it"
                )
        await ws.send_json(self.registration_msg())
        async with asyncio.timeout(_wc.RECEIVE_TIMEOUT):
            response = await ws.receive_json()
        kind = response.get("type")
        if kind == "error":
            raise PairingRefused(str(response.get("error") or "the TV refused the registration"))
        if kind == "response" and (response.get("payload") or {}).get("pairingType") == "PROMPT":
            self.prompted = True
            wait = self.prompt_grace if self.pair_timeout is None else self.pair_timeout
            try:
                response = await ws.receive_json(timeout=wait)
            except TimeoutError:
                if self.pair_timeout is None:
                    raise KeyNotAccepted("the TV doesn't accept the stored key and asked to pair again") from None
                raise WebOsTvPairError(f"nobody accepted the pairing request on the TV within {wait:.0f}s") from None
            kind = response.get("type")
            if kind == "error":
                raise WebOsTvPairError(str(response.get("error") or "the pairing request was declined"))
        if kind == "registered":
            key = (response.get("payload") or {}).get("client-key")
            if isinstance(key, str) and key:
                self.client_key = key
        if not self.client_key:
            raise WebOsTvPairError("the TV didn't issue a client key")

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
    """One request, bounded by timeout. Raises Refused, TimeoutError or ConnectionLost (item 4 above)."""
    try:
        async with asyncio.timeout(timeout):
            return await client.request(uri, payload)
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise  # this task really is being cancelled
        raise ConnectionLost("the connection closed before the TV answered") from None
    except WebOsTvCommandTimeoutError as exc:
        raise TimeoutError(str(exc)) from exc
    except WebOsTvServiceNotFoundError as exc:
        raise Refused(str(exc)) from exc  # the library's text: "404 no such service or method"
    except WebOsTvResponseTypeError as exc:
        response = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
        raise Refused(str(response.get("error") or exc)) from exc
    except WebOsTvCommandError as exc:
        if client.connection is None:  # "Not connected, can't execute command"
            raise ConnectionLost(str(exc)) from exc
        raise Refused(str(exc)) from exc  # e.g. returnValue false
    except aiohttp.ClientError as exc:
        raise ConnectionLost(str(exc) or type(exc).__name__) from exc
