"""compat.py: what it overrides in aiowebostv, and the library internals it relies on.

The contract tests fail when an aiowebostv release moves what compat.py
overrides, so the version pin can only move once this file says it's safe.
"""

from __future__ import annotations

import asyncio
import inspect
import time
from importlib.metadata import version

import aiohttp
import pytest
from aiowebostv import WebOsClient, WebOsTvPairError
from aiowebostv import webos_client as wc
from aiowebostv.exceptions import (
    WebOsTvCommandError,
    WebOsTvCommandTimeoutError,
    WebOsTvConnectionError,
    WebOsTvRegistrationError,
    WebOsTvResponseTypeError,
)

from webos_mcp.compat import (
    NO_ANSWER,
    CompatClient,
    ConnectionLost,
    KeyNotAccepted,
    PairingRefused,
    Refused,
    RegistrationRefused,
    WrongCertificate,
    WrongDevice,
    ask,
    describe,
)
from webos_mcp.sim.fake_tv import BLACKLISTED, DENIED, NOT_FOUND, STILL_BOOTING, Faults

from .conftest import fingerprint

pytestmark = pytest.mark.anyio

POINTER = "com.webos.service.networkinput/getPointerInputSocket"


# --- the contract with aiowebostv's internals --------------------------------------------
def test_version_is_inside_the_pin():
    major, minor = (int(x) for x in version("aiowebostv").split(".")[:2])
    assert (major, minor) == (2, 0)


def test_connect_handler_still_calls_what_we_override():
    src = inspect.getsource(WebOsClient.connect_handler)
    assert "await self._check_registration(main_ws)" in src
    assert "input_ws = await self._create_input_ws()" in src
    assert "self._rx_msgs_input_ws(input_ws)" in src  # read in a task; its end closes everything
    assert "self.input_connection = input_ws" in src


def test_overridden_signatures_match():
    for name in ("_check_registration", "_create_input_ws"):
        ours, theirs = inspect.signature(getattr(CompatClient, name)), inspect.signature(getattr(WebOsClient, name))
        assert list(ours.parameters) == list(theirs.parameters), name


def test_what_we_read_from_the_library_exists():
    assert isinstance(wc.RECEIVE_TIMEOUT, int | float)
    client_src = inspect.getsource(WebOsClient)
    assert 'self.tv_info.hello = response["payload"]' in client_src  # hello lands before registration
    assert "await self.input_connection.send_str(message)" in inspect.getsource(WebOsClient.input_command)
    # the stand-in for a refused pointer socket is closed like a real one: .closed, then await .close()
    assert "self._close_websockets(main_ws, input_ws)" in inspect.getsource(WebOsClient._closeout_tasks)
    close_src = inspect.getsource(WebOsClient._close_websockets)
    assert "web_socket.closed" in close_src and "web_socket.close()" in close_src
    assert list(inspect.signature(WebOsClient._receive_handshake_msg).parameters) == ["self", "ws"]


async def test_the_manifest_we_send_is_unsigned():
    # ASSUMPTION W-SIGNED-403, W-MANIFEST. The library's own default is the signed one.
    def manifest(client: WebOsClient) -> dict:
        return client.registration_msg()["payload"]["manifest"]

    ours, theirs = manifest(CompatClient("192.0.2.1", "k" * 32)), manifest(WebOsClient("192.0.2.1", "k" * 32))
    assert "signatures" not in ours and "signed" not in ours
    assert "signatures" in theirs and "signed" in theirs
    # what aiowebostv 0.10.0 sent, and the TVs were paired with: every permission, in the outer list
    assert ours["permissions"] == sorted({*theirs["permissions"], *theirs["signed"]["permissions"]})
    assert len(ours["permissions"]) == 37


async def test_every_registration_is_unsigned_even_after_a_refusal(tvs):
    # the library turns signed_manifest back on when the unsigned one is refused as well; ours never does
    tv = await tvs("c5-webos26", faults=Faults(reject_registration=BLACKLISTED))
    client = CompatClient(tv.host, "k" * 32)
    for _ in range(2):
        with pytest.raises(RegistrationRefused):
            await client.connect()
        await client.disconnect()
    assert tv.events("register") == [("register", {"signed": False, "with_key": True})] * 2


async def test_a_close_before_the_hello_is_a_connection_error(tvs):
    # ASSUMPTION W-HELLO-1008. No __cause__, which is how describe() knows the library itself raised it.
    tv = await tvs("c5-webos25", faults=Faults(close_before_hello=1))
    tv.pair_with("k" * 32)
    client = CompatClient(tv.host, "k" * 32)
    try:
        with pytest.raises(WebOsTvConnectionError, match="closed during handshake") as exc:
            await client.connect()
        assert exc.value.__cause__ is None and "still starting" in describe(exc.value)
        assert tv.events("closed-at-hello") == [("closed-at-hello",)]
    finally:
        await client.disconnect()


# --- registration ------------------------------------------------------------------------
async def test_pairing_waits_for_acceptance(tvs):
    tv = await tvs("c5-webos25", accept_after=0.3)  # TLS only: the session is on 3001
    client = CompatClient(tv.host, None, pair_timeout=5)
    await client.connect()
    try:
        assert client.client_key in tv.keys and client.prompted
        assert client.port() == 3001 and client.cert_sha256() and len(client.cert_sha256()) == 64
    finally:
        await client.disconnect()


async def test_plain_port_has_no_certificate(tvs):
    tv = await tvs("c7")
    client = CompatClient(tv.host, None, pair_timeout=5)
    await client.connect()
    try:
        assert (client.port(), client.cert_sha256()) == (3000, None)
    finally:
        await client.disconnect()


async def test_nobody_accepts(tvs):
    tv = await tvs("g1", pairing="ignore")
    with pytest.raises(WebOsTvPairError, match="nobody accepted"):
        await CompatClient(tv.host, None, pair_timeout=0.3).connect()


async def test_declined(tvs):
    tv = await tvs("g1", pairing="decline")
    with pytest.raises(WebOsTvPairError, match="403 User rejected"):
        await CompatClient(tv.host, None, pair_timeout=5).connect()


async def test_a_known_key_connects_without_a_dialog(tvs):
    tv = await tvs("c5-webos25")
    tv.pair_with("k" * 32)
    client = CompatClient(tv.host, "k" * 32, expected_uuid=tv.profile.uuid)
    await client.connect()
    await client.disconnect()
    assert tv.events("prompt") == [] and not client.prompted  # ASSUMPTION W-REGISTERED-DIRECT


async def test_prompt_then_registered_is_still_a_known_key(tvs):
    tv = await tvs("g1", faults=Faults(prompt_then_registered=True))
    tv.pair_with("k" * 32)
    client = CompatClient(tv.host, "k" * 32)
    await client.connect()
    await client.disconnect()


async def test_a_stale_key_fails_fast_and_closes_the_dialog(tvs):
    # ASSUMPTION W-STALE-KEY, W-PROMPT-DISMISS
    tv = await tvs("g1", accept_after=1.0)
    client = CompatClient(tv.host, "0" * 32, prompt_grace=0.2)
    t0 = time.monotonic()
    with pytest.raises(KeyNotAccepted):
        await client.connect()
    assert time.monotonic() - t0 < 1.0  # not aiowebostv's 10 s, and not a TimeoutError
    await asyncio.sleep(1.1)
    assert tv.events("prompt") == [("prompt",)] and tv.events("prompt-dismissed") == [("prompt-dismissed",)]


async def test_a_connection_closed_with_the_dialog_up_is_a_refused_key_too(tvs, monkeypatch):
    # ASSUMPTION W-STALE-KEY: read as an ordinary failed attempt it would be retried, and show the dialog again
    tv = await tvs("g1")
    register = tv._register

    async def prompt_then_close(ws, uid, payload):
        tv.pairing = "ignore"
        await register(ws, uid, payload)
        await ws.close()
        return False

    monkeypatch.setattr(tv, "_register", prompt_then_close)
    with pytest.raises(KeyNotAccepted):
        await CompatClient(tv.host, "0" * 32, prompt_grace=5.0).connect()
    with pytest.raises(WebOsTvConnectionError):  # while pairing there is no key to call refused
        await CompatClient(tv.host, None, pair_timeout=5.0).connect()


async def test_a_close_during_registration_is_a_connection_error(tvs, monkeypatch):
    tv = await tvs("g1")

    async def close(ws, uid, payload):
        await ws.close()
        return False

    monkeypatch.setattr(tv, "_register", close)
    with pytest.raises(WebOsTvConnectionError):
        await CompatClient(tv.host, "k" * 32).connect()


async def test_the_tvs_own_reason_is_kept(tvs):
    # ASSUMPTION W-SIGNED-403: and told apart from a dialog that someone declined
    tv = await tvs("c5-webos26", faults=Faults(reject_registration=BLACKLISTED))
    with pytest.raises(PairingRefused, match="blacklisted certificate detected"):
        await CompatClient(tv.host, None, pair_timeout=5).connect()


async def test_a_refusal_with_a_stored_key_is_transient(tvs):
    # ASSUMPTION W-REG-BOOTING: the library's own class for it, and not a pairing error
    tv = await tvs("c7", faults=Faults(refuse_known_key=1))
    tv.pair_with("k" * 32)
    client = CompatClient(tv.host, "k" * 32)
    with pytest.raises(WebOsTvRegistrationError) as exc:
        await client.connect()
    await client.disconnect()
    assert str(exc.value) == STILL_BOOTING and not isinstance(exc.value, WebOsTvPairError)
    assert describe(exc.value) == f"the TV refused the registration ({STILL_BOOTING}); it may still be starting"
    assert not client.prompted and tv.events("prompt") == []
    client = CompatClient(tv.host, "k" * 32)
    await client.connect()
    await client.disconnect()


async def test_an_error_after_a_prompt_is_a_pairing_error_even_with_a_stored_key(tvs, monkeypatch):
    tv = await tvs("g1")

    async def prompt_then_error(ws, uid, payload):
        await ws.send_json({"type": "response", "id": uid, "payload": {"pairingType": "PROMPT"}})
        await ws.send_json({"type": "error", "id": uid, "error": STILL_BOOTING, "payload": {}})
        return False

    monkeypatch.setattr(tv, "_register", prompt_then_error)
    with pytest.raises(WebOsTvPairError, match="400 prevent"):
        await CompatClient(tv.host, "k" * 32).connect()


def test_describe_quotes_only_the_tvs_part_of_a_refused_registration():
    said = describe(RegistrationRefused("400 no\nway\x1b" + "x" * 200))
    assert said.startswith("the TV refused the registration (400 nowayxx") and "x" * 80 not in said
    assert said.isprintable()
    # one the library worded itself is not ours to quote
    assert "192.0.2.7" not in describe(WebOsTvRegistrationError("Failed to register with 192.0.2.7"))


async def test_a_key_is_never_sent_to_another_device(tvs):
    # ASSUMPTION W-UUID-STABLE
    tv = await tvs("g1")
    with pytest.raises(WrongDevice):
        await CompatClient(tv.host, "k" * 32, expected_uuid="someone-else").connect()
    assert tv.events("register") == []


async def test_a_key_is_sent_only_to_the_certificate_seen_at_pairing(tvs):
    # ASSUMPTION W-TLS-CERT
    tls, plain = await tvs("c5-webos25"), await tvs("c7")
    tls.pair_with("k" * 32)
    for tv, shows in ((tls, "different TLS certificate"), (plain, "no TLS certificate")):
        client = CompatClient(tv.host, "k" * 32, expected_uuid=tv.profile.uuid, expected_cert="00" * 32)
        with pytest.raises(WrongCertificate, match=shows):
            await client.connect()
        assert tv.events("register") == []
    client = CompatClient(tls.host, "k" * 32, expected_uuid=tls.profile.uuid, expected_cert=fingerprint(tls))
    await client.connect()
    await client.disconnect()


# --- the pointer socket --------------------------------------------------------------------
async def test_a_refused_pointer_socket_only_costs_buttons(tvs):
    # ASSUMPTION W-INPUT-SOCKET: plain aiowebostv fails the whole connection (test_wire).
    tv = await tvs("g1", faults=Faults(deny={POINTER: DENIED}))
    client = CompatClient(tv.host, None, pair_timeout=5)
    await client.connect()
    try:
        assert client.buttons_denied and client.is_connected()
        with pytest.raises(WebOsTvCommandError, match="refused the pointer socket"):
            await client.button("HOME")
        await client.set_volume(15)  # everything else still works
        await asyncio.sleep(0.2)
        assert client.is_connected() and tv.volume == 15
    finally:
        await client.disconnect()
    assert not client.is_connected()


async def test_other_errors_on_the_pointer_socket_still_fail(tvs):
    tv = await tvs("g1", faults=Faults(deny={POINTER: "500 Application error"}))
    with pytest.raises(WebOsTvConnectionError) as exc:
        await CompatClient(tv.host, None, pair_timeout=5).connect()
    assert isinstance(exc.value.__cause__, WebOsTvResponseTypeError)
    assert describe(exc.value) == "the TV refused a request while connecting (500 Application error)"


# --- describe(): our words, never the library's ----------------------------------------------
def caused(cause: BaseException | None) -> WebOsTvConnectionError:
    exc = WebOsTvConnectionError("Failed to connect to wss://192.0.2.7:3001: SomeError('192.0.2.7')")
    exc.__cause__ = cause
    return exc


@pytest.mark.parametrize(
    ("cause", "says"),
    [
        (TimeoutError(), NO_ANSWER),
        (WebOsTvCommandTimeoutError("Response timed out for x with uid 1"), NO_ANSWER),
        (ConnectionRefusedError("192.0.2.7"), "connection refused"),
        (aiohttp.ServerDisconnectedError("192.0.2.7"), "closed the connection"),
        (ConnectionResetError("192.0.2.7"), "closed the connection"),
        (WebOsTvCommandError("Connection closed"), "while connecting"),
        (WebOsTvResponseTypeError({"error": "500 no\nway" + "x" * 200}), "500 noway"),
        (ValueError("192.0.2.7"), "the connection failed (ValueError)"),
        (None, "still starting"),
    ],
)
def test_describe_never_quotes_the_library(cause, says):
    text = describe(caused(cause))
    assert says in text and "192.0.2.7" not in text and "\n" not in text and len(text) < 150


async def test_describe_a_port_nobody_listens_on():
    with pytest.raises(WebOsTvConnectionError, match="127.0.0.9") as exc:  # the library names the address
        await CompatClient("127.0.0.9", "k" * 32).connect()
    assert describe(exc.value) == "connection refused (off, or the control ports are closed)"


def test_describe_leaves_a_commands_answer_alone():
    assert describe(WebOsTvCommandError("no such app")) == "no such app"
    assert describe(KeyNotAccepted("ours")) == "ours"


# --- ask(): what a failed request means (item 5 in compat.py) --------------------------------
@pytest.fixture
async def connected_g1(tvs):
    tv = await tvs("g1")
    tv.pair_with("k" * 32)
    client = CompatClient(tv.host, "k" * 32)
    await client.connect()
    yield tv, client
    await client.disconnect()


VOLUME = "audio/getVolume"


@pytest.mark.parametrize(("error", "denied"), [(DENIED, True), (NOT_FOUND, True), ("500 Application error", False)])
async def test_ask_an_error_reply_is_a_refusal(connected_g1, error, denied):
    tv, client = connected_g1
    tv.faults.deny = {VOLUME: error}
    with pytest.raises(Refused) as exc:
        await ask(client, VOLUME, None, 5.0)
    assert (exc.value.error, exc.value.denied) == (error, denied)


async def test_ask_no_reply_in_time(connected_g1):
    tv, client = connected_g1
    tv.faults.slow = 1.0
    with pytest.raises(TimeoutError):
        await ask(client, VOLUME, None, 0.2)


async def test_ask_a_connection_that_drops_is_not_a_refusal(connected_g1):
    tv, client = connected_g1
    tv.faults.slow = 2.0
    waiting = asyncio.create_task(ask(client, VOLUME, None, 5.0))
    await asyncio.sleep(0.2)
    await tv.unplug()
    with pytest.raises(ConnectionLost):
        await waiting
    with pytest.raises(ConnectionLost):  # and once it is gone
        await ask(client, VOLUME, None, 5.0)


async def test_ask_a_send_on_a_closing_socket_is_not_a_refusal(connected_g1, monkeypatch):
    # The library raises the same class as for a refusal here, and client.connection can still be set
    _, client = connected_g1

    async def closing(message):
        raise aiohttp.ClientConnectionResetError("Cannot write to closing transport")

    monkeypatch.setattr(client.connection, "send_json", closing)
    with pytest.raises(ConnectionLost):
        await ask(client, VOLUME, None, 5.0)
    assert client.connection is not None


async def test_ask_can_still_be_cancelled(connected_g1):
    tv, client = connected_g1
    tv.faults.slow = 1.0
    waiting = asyncio.create_task(ask(client, VOLUME, None, 5.0))
    await asyncio.sleep(0.2)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
