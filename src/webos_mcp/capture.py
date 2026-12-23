"""`mcp-server-webos capture`: record what a real TV answers, redacted, for contract tests.

The simulator's answers come from other people's captures and from reading
aiowebostv; this is how they get checked against the owner's TVs. capture
connects with the stored key, makes read-only requests only (nothing that
changes the TV), and writes one JSON file per TV:

    {"profile": "g1", "model": ..., "platform": ..., "hello": {...},
     "exchanges": [{"uri": "audio/getVolume", "type": "response", "payload": {...}}, ...]}

A request that sends a payload records it as "request". "type" is "response",
"error" (the TV said no), or "no_answer" (nothing within the timeout). A lost
connection ends the capture: it would otherwise read as the TV refusing.

Addresses, MACs, serial numbers, UUIDs and keys are redacted before the file
is written, so it can be committed to src/webos_mcp/sim/fixtures/, where
tests/test_contract.py replays each request against the matching simulator
profile and compares the shape of the answers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aiowebostv import endpoints as ep

from . import keystore, picture
from .compat import CompatClient, Refused, ask
from .config import TvSettings
from .redact import redact

# Read-only: each asks, none changes anything.
READ_ONLY_URIS = (
    ep.GET_SYSTEM_INFO,
    ep.GET_SOFTWARE_INFO,
    ep.GET_CONNECTION_INFO,
    ep.GET_POWER_STATE,
    ep.GET_CURRENT_APP_INFO,
    ep.GET_AUDIO_STATUS,
    ep.GET_VOLUME,
    ep.GET_APPS,
    ep.GET_INPUTS,
    ep.GET_SOUND_OUTPUT,
    ep.GET_MEDIA_FOREGROUND_APP_INFO,
    ep.INPUT_SOCKET,
)
REQUEST_TIMEOUT = 10.0


# (uri, payload to send or None). The picture reads are probes: see picture.capture_payloads.
Request = tuple[str, dict[str, Any] | None]
REQUESTS: tuple[Request, ...] = (
    *((uri, None) for uri in READ_ONLY_URIS),
    *((picture.URI, payload) for payload in picture.capture_payloads()),
)


async def exchanges(client: CompatClient, requests: tuple[Request, ...] = REQUESTS) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for uri, payload in requests:
        record: dict[str, Any] = {"uri": uri}
        if payload is not None:
            record["request"] = payload
        try:
            record |= {"type": "response", "payload": await ask(client, uri, payload, REQUEST_TIMEOUT)}
        except Refused as exc:
            record |= {"type": "error", "error": exc.error}
        except TimeoutError:
            record["type"] = "no_answer"
        out.append(record)
    return out


async def capture(tv: TvSettings, profile: str, out_dir: Path, timeout: float = 10.0) -> Path:
    client = CompatClient(
        tv.host, keystore.get(tv.uuid), expected_uuid=tv.uuid, expected_cert=tv.cert_sha256, connect_timeout=timeout
    )
    await client.connect()
    try:
        record = {
            "profile": profile,
            "model": tv.model,
            "platform": client.tv_info.hello.get("deviceOSReleaseVersion"),
            "port": client.port(),
            "hello": client.tv_info.hello,
            "exchanges": await exchanges(client),
        }
    finally:
        await client.disconnect()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{profile}.json"
    path.write_text(redact(json.dumps(record, indent=1, sort_keys=True)) + "\n")
    return path
