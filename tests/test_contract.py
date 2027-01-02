"""Captured answers from the real TVs vs. what the simulator answers.

`mcp-server-webos capture --tv <name> --profile <p>` records a TV's answers to
read-only requests, redacted; committed to src/webos_mcp/sim/fixtures/, each
file becomes a test here. For every request, the simulator profile must give
the same kind of answer (a response or an error), and every field the
simulator puts in a response must be in the TV's too, with the same JSON
type: the simulator may know less than the TV, but it may not claim what the
TV doesn't do. A request that sent a payload is replayed with it, and the
fields inside a reply's "settings" are compared the same way. The port the TV's
session was on (3000 or 3001) must be one the profile answers on; it need not be the one our
session uses, because that order is the library's (aiowebostv 0.10.0, which made the first
captures, tried 3000 first; 2.x tries 3001 first).
Until there are captures, this skips, saying so.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from webos_mcp import picture
from webos_mcp.capture import exchanges
from webos_mcp.compat import CompatClient

pytestmark = pytest.mark.anyio

FIXTURES = sorted((Path(__file__).parent.parent / "src/webos_mcp/sim/fixtures").glob("*.json"))


def kind(value: object) -> str:
    return type(value).__name__.replace("int", "number").replace("float", "number")


def differences(captured: list[dict], ours: list[dict]) -> list[str]:
    """Where the simulator claims something the TV's captured answers don't."""
    problems: list[str] = []
    for real, fake in zip(captured, ours, strict=True):
        name = real["uri"]
        if "request" in real:
            flag = " current_app" if real["request"].get("current_app") else ""
            name += f" {real['request'].get('keys')}{flag}"
        if real["type"] != fake["type"]:
            said = real.get("error") or "a response"
            problems.append(f"{name}: the TV gave {real['type']} ({said}), the simulator gave {fake['type']}")
            continue
        if real["type"] != "response":
            continue
        pairs = [("", real["payload"], fake["payload"])]
        while pairs:
            where, theirs, mine = pairs.pop(0)
            for key, value in mine.items():
                if key not in theirs:
                    problems.append(f"{name}: the simulator sends '{where}{key}', the TV doesn't")
                elif kind(theirs[key]) != kind(value):
                    problems.append(
                        f"{name}: '{where}{key}' is {kind(theirs[key])} on the TV, {kind(value)} in the simulator"
                    )
                elif key == "settings" and isinstance(value, dict):
                    pairs.append((f"{where}settings.", theirs[key], value))
    return problems


@pytest.mark.skipif(not FIXTURES, reason="no captures from real TVs yet (HARDWARE_VALIDATION.md step 1)")
@pytest.mark.parametrize("fixture", FIXTURES, ids=[f.stem for f in FIXTURES])
async def test_simulator_matches_capture(tvs, fixture):
    captured = json.loads(fixture.read_text())
    tv = await tvs(captured["profile"])
    tv.pair_with("k" * 32)
    client = CompatClient(tv.host, "k" * 32)
    await client.connect()
    try:
        ours = await exchanges(client, tuple((e["uri"], e.get("request")) for e in captured["exchanges"]))
    finally:
        await client.disconnect()
    # Every difference at once, not just the first: each capture is a trip to a real TV, so one run
    # should say everything the simulator gets wrong about it.
    problems: list[str] = []
    # A session on a port says the TV answers there (ASSUMPTION W-PORTS)
    answers = {port for port, up in ((3000, tv.profile.port3000 == "ws"), (3001, tv.profile.wss)) if up}
    if captured.get("port") is not None and captured["port"] not in answers:
        problems.append(f"port: the TV's session was on {captured['port']}, the simulator answers on {answers}")
    problems += differences(captured["exchanges"], ours)
    assert not problems, f"{fixture.name}: {len(problems)} difference(s)\n  " + "\n  ".join(problems)


async def test_picture_probes_are_replayed_with_their_payloads(tvs):
    tv = await tvs("g1")
    tv.pair_with("k" * 32)
    del tv.picture["motionEyeCare"]
    probes = tuple((picture.URI, p) for p in picture.capture_payloads())
    client = CompatClient(tv.host, "k" * 32)
    await client.connect()
    try:
        ours = await exchanges(client, probes)
    finally:
        await client.disconnect()
    assert [e["request"] for e in ours] == [p for _, p in probes]
    assert [p for _, _, p in tv.journal[-len(probes) :]] == [p for _, p in probes]
    by_keys = {(tuple(e["request"]["keys"]), e["request"].get("current_app", False)): e for e in ours}
    assert by_keys[picture.LIST_KEYS, False]["type"] == "error"  # one missing key refuses the list
    assert by_keys[("motionEyeCare",), False]["type"] == "error"
    assert by_keys[("backlight",), False]["payload"]["settings"] == {"backlight": 80}
    assert by_keys[("truMotionMode",), False]["type"] == "error"
    assert by_keys[("truMotionMode",), True]["type"] == "response"


@pytest.mark.parametrize(
    ("theirs", "said"),
    [
        ({"backlight": 80}, None),
        ({"backlight": 80, "contrast": "85"}, None),  # the TV may know more than the simulator
        ({"contrast": "85"}, "the simulator sends 'settings.backlight', the TV doesn't"),
        ({"backlight": "80"}, "'settings.backlight' is str on the TV, number in the simulator"),
    ],
)
def test_the_fields_inside_settings_are_compared(theirs, said):
    def reply(settings: dict) -> list[dict]:
        payload = {"category": "picture", "settings": settings, "returnValue": True}
        return [{"uri": picture.URI, "request": {"keys": ["backlight"]}, "type": "response", "payload": payload}]

    problems = differences(reply(theirs), reply({"backlight": 80}))
    assert not problems if said is None else said in problems[0]
