"""Reading a TV's picture settings: the fixed key list, what `capture` probes with, and the signal type.

The request is `settings/getSystemSettings` for the `picture` category. The
protocol details come from a source review of webos-picture-tuner (its author
tried it on one C2 with webOS 7); none has been seen on the owner's TVs.
Nothing here writes: there is no setSystemSettings anywhere in this server.

The key list is fixed. A caller-chosen category or key would be the settings
passthrough docs/OUT_OF_SCOPE.md refuses.
"""

from __future__ import annotations

from typing import Any, Literal

from aiowebostv import endpoints as ep

URI = ep.GET_SYSTEM_SETTINGS  # ASSUMPTION W-PICTURE-READ

# Asked for together. One key the TV doesn't know may refuse them all (ASSUMPTION W-PICTURE-ALL-OR-NOTHING).
LIST_KEYS = (
    "pictureMode",
    "backlight",
    "contrast",
    "brightness",
    "color",
    "tint",
    "sharpness",
    "colorTemperature",
    "gamma",
    "colorGamut",
    "dynamicContrast",
    "dynamicColor",
    "peakBrightness",
    "hdrDynamicToneMapping",
    "realCinema",
    "noiseReduction",
    "mpegNoiseReduction",
    "smoothGradation",
    "superResolution",
    "motionEyeCare",
    "energySaving",
)
# Kept per app, so it is asked for on its own, for the current one (ASSUMPTION W-TRUMOTION-APP)
MOTION_KEY = "truMotionMode"
ALL_KEYS = (*LIST_KEYS, MOTION_KEY)
# Returned as integers: the tuner saw backlight as a number and the other numbers as strings
NUMERIC_KEYS = frozenset(("backlight", "contrast", "brightness", "color", "tint", "sharpness", "colorTemperature"))

Signal = Literal["sdr", "hdr", "dolby_vision"]


def signal(mode: str | None) -> Signal | None:
    """The kind of signal a picture mode belongs to, by its name (ASSUMPTION W-PICTURE-SIGNAL).

    The TV keeps separate modes per signal. HDR10 and HLG share the "hdr" names, so they look alike."""
    if not mode:
        return None  # not "sdr": nothing is known
    if mode.startswith("dolbyHdr"):
        return "dolby_vision"
    return "hdr" if mode.startswith(("hdr", "technicolorHdr")) else "sdr"


def request_payload(keys: tuple[str, ...], current_app: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {"category": "picture", "keys": list(keys)}
    if current_app:
        payload["current_app"] = True
    return payload


def capture_payloads() -> list[dict[str, Any]]:
    """What `capture` asks, each way answering a different question about the TV."""
    return [
        request_payload(ALL_KEYS),  # with truMotionMode and no flag: is the whole list refused?
        request_payload(LIST_KEYS),  # the list webos_get_picture asks for
        *(request_payload((key,)) for key in ALL_KEYS),  # which keys does this TV have?
        request_payload((MOTION_KEY,), current_app=True),  # is the flag needed? (without it: just above)
    ]
