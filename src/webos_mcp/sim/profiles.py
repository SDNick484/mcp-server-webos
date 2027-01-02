"""What each simulated TV answers, and where each behavior comes from.

A profile is one generation of TV as far as anyone knows it. Every field that
differs between generations names its source in SOURCES (or is marked
GUESSED), the way mcp-server-shieldtv's simulator does: a green test run is
only worth what these claims are worth, and HARDWARE_VALIDATION.md is how
they get checked.

The four profiles are the owner's TVs: the C7 and the G1 as they are, and the
C5 before and after the webOS 26 update LG has been rolling out to 2025 sets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Port3000 = Literal["ws", "refuse", "accept_close", "blackhole"]


def _app(app_id: str, title: str) -> dict[str, Any]:
    return {"id": app_id, "title": title}


def _input(n: int, label: str, connected: bool) -> dict[str, Any]:
    # ASSUMPTION W-INPUT-IDS: id HDMI_n, appId com.webos.app.hdmiN, the user's label
    return {"id": f"HDMI_{n}", "label": label, "appId": f"com.webos.app.hdmi{n}", "connected": connected}


# Installed apps on every simulated TV: the allow-listed ones, Live TV and a
# browser (to show that apps outside the allow-list are never offered).
APPS: list[dict[str, Any]] = [
    _app("netflix", "Netflix"),
    _app("youtube.leanback.v4", "YouTube"),
    _app("amazon", "Prime Video"),
    _app("com.disney.disneyplus-prod", "Disney+"),
    _app("cdp-30", "Plex"),
    _app("com.apple.appletv", "Apple TV"),
    _app("com.webos.app.livetv", "Live TV"),
    _app("com.webos.app.browser", "Web Browser"),
    # For the `apps` command: a third-party app nobody allow-listed yet, LG's store, an
    # LG app that is neither excluded nor third-party, and an input launch point.
    _app("crunchyroll", "Crunchyroll"),
    _app("com.webos.app.discovery", "LG Content Store"),
    _app("com.webos.app.photovideo", "Photo & Video"),
    _app("com.webos.app.hdmi1", "HDMI 1"),
]

# The TV usually sits on one HDMI input from the receiver. HDMI 3 is labeled
# "Apple TV" on purpose: the same words as an app, so "never guess" is tested.
INPUTS: list[dict[str, Any]] = [
    _input(1, "Onkyo", True),
    _input(2, "HDMI 2", False),
    _input(3, "Apple TV", True),
]


# The picture category, for settings/getSystemSettings. The values are GUESSED; that backlight is a
# number and the other numbers are strings is what webos-picture-tuner saw on a C2 with webOS 7.
# Every profile has every key: which keys each TV really has is what `capture` is for.
PICTURE: dict[str, Any] = {
    "pictureMode": "cinema",
    "backlight": 80,
    "contrast": "85",
    "brightness": "50",
    "color": "55",
    "tint": "0",
    "sharpness": "10",
    "colorTemperature": "-40",
    "gamma": "high2",
    "colorGamut": "auto",
    "dynamicContrast": "off",
    "dynamicColor": "off",
    "peakBrightness": "off",
    "hdrDynamicToneMapping": "on",
    "truMotionMode": "off",
    "realCinema": "on",
    "noiseReduction": "off",
    "mpegNoiseReduction": "off",
    "smoothGradation": "off",
    "superResolution": "off",
    "motionEyeCare": "off",
    "energySaving": "off",
}


@dataclass(frozen=True)
class Profile:
    key: str
    model: str
    os_version: str  # hello deviceOSVersion
    release_version: str  # hello deviceOSReleaseVersion (ASSUMPTION W-HELLO-VERSION)
    uuid: str
    serial: str | None  # None: getSystemInfo has no serialNumber (the C7's capture)
    wired_mac: str
    wifi_mac: str
    wired: bool  # which interface the TV uses
    port3000: Port3000  # ASSUMPTION W-PORTS, W-PORT3000-CLOSE
    wss: bool  # answers TLS WebSocket on 3001
    power_state: bool  # getPowerState exists; False: 404, as on pre-2017 sets (ASSUMPTION W-C7-NO-POWERSTATE)
    screen_off_uri: str | None  # None: no screen-off endpoint (ASSUMPTION W-SCREEN-OFF)
    standby_socket: bool  # the socket stays up in standby (ASSUMPTION W-STANDBY-SOCKET)
    blacklist_signature: bool  # 403 for a signed manifest (ASSUMPTION W-SIGNED-403)
    software_info: dict[str, Any] | None  # None: 401 (ASSUMPTION W-SWINFO-401)
    pairing_types: tuple[str, ...]
    sound_output: str  # ASSUMPTION W-SOUND-OUTPUT
    volume_flat: bool  # audio/getVolume without the volumeStatus wrapper (older webOS)
    volume_syncable: bool | None  # volumeSyncable in the volume status; None: not sent (W-VOLUME-SYNCABLE)
    media_info: bool  # com.webos.media/getForegroundAppInfo exists; False: 404 (ASSUMPTION W-NOW-PLAYING)
    ime_lengths: bool  # a focused field reports surroundingTextLength (ASSUMPTION W-IME-LENGTH)
    search_links: bool  # YouTube acts on a contentTarget search link (ASSUMPTION W-YOUTUBE-SEARCH)
    apps: list[dict[str, Any]] = field(default_factory=lambda: [dict(a) for a in APPS])
    inputs: list[dict[str, Any]] = field(default_factory=lambda: [dict(i) for i in INPUTS])
    picture: dict[str, Any] = field(default_factory=lambda: dict(PICTURE))


TVPOWER = "com.webos.service.tvpower/power/turnOffScreen"

PROFILES: dict[str, Profile] = {
    "c7": Profile(
        key="c7",
        model="OLED65C7P-U",
        os_version="1.2.0",  # GUESSED
        release_version="3.9.3",  # the Bedroom C7's hello (pair, 2026-10-17): sold as webOS 3.5
        uuid="7c7c7c7c-0000-4000-8000-000000000017",
        serial=None,  # no serialNumber in getSystemInfo: the Bedroom C7's capture, 2026-10-17
        wired_mac="a8:23:fe:00:17:01",
        wifi_mac="a8:23:fe:00:17:02",
        wired=True,
        port3000="ws",
        wss=False,
        power_state=True,  # it answers getPowerState after all: the C7's capture, 2026-10-17 (W-C7-NO-POWERSTATE)
        screen_off_uri=TVPOWER,  # the same as the newer TVs: blanked and back, 2026-10-17 (W-SCREEN-OFF)
        standby_socket=False,
        blacklist_signature=False,
        software_info=None,  # 401 on webOS 3.5 too: the C7's capture, 2026-10-17 (W-SWINFO-401)
        pairing_types=("PROMPT", "PIN"),
        sound_output="tv_speaker",
        volume_flat=True,
        volume_syncable=None,  # neither field in the C7's capture (fixtures/c7.json)
        media_info=False,  # 404, as on the G1: the C7's capture, 2026-10-17 (W-NOW-PLAYING)
        ime_lengths=False,  # the C7 in LG's search, 2026-11-09
        search_links=False,  # YouTube ignored contentTarget on the C7, 2026-11-09
    ),
    "g1": Profile(
        key="g1",
        model="OLED77G1PUA",
        os_version="4.1.0",  # GUESSED
        release_version="6.5.3",  # the Family Room G1's hello, 2026-10-16
        uuid="61616161-0000-4000-8000-000000000021",
        serial="107ABCD00021",
        wired_mac="a8:23:fe:00:21:01",
        wifi_mac="a8:23:fe:00:21:02",
        wired=False,
        port3000="ws",  # 3000 and 3001 both open: the G1's doctor run, 2026-10-16 (W-PORTS)
        wss=True,
        power_state=True,
        screen_off_uri=TVPOWER,
        standby_socket=True,
        blacklist_signature=False,
        software_info=None,  # 401 on webOS 6 too: the G1's capture, 2026-10-16 (W-SWINFO-401)
        pairing_types=("PROMPT", "PIN", "COMBINED"),
        sound_output="external_arc",
        volume_flat=False,
        volume_syncable=None,  # neither field in the G1's capture (fixtures/g1.json); webOS 6: aiowebostv PR #790
        media_info=False,  # 404 on webOS 6: the G1's capture, 2026-10-16 (W-NOW-PLAYING)
        ime_lengths=True,  # the G1 in LG's search, 2026-11-09
        search_links=True,  # the G1, 2026-11-09
    ),
    "c5-webos25": Profile(
        key="c5-webos25",
        model="OLED65C5PUA",
        os_version="4.1.0",  # GUESSED
        release_version="10.3.1",  # a C5 owner's TV Information screen, HA core #172703
        uuid="c5c5c5c5-0000-4000-8000-000000000025",
        serial="507ABCD00025",
        wired_mac="a8:23:fe:00:25:01",
        wifi_mac="a8:23:fe:00:25:02",
        wired=False,
        port3000="refuse",
        wss=True,
        power_state=True,
        screen_off_uri=TVPOWER,
        standby_socket=True,
        blacklist_signature=False,
        software_info=None,  # 401 on webOS 25 too: the Office C5's capture, 2026-10-16 (W-SWINFO-401)
        pairing_types=("PROMPT", "PIN", "COMBINED"),
        sound_output="external_arc",
        volume_flat=False,
        volume_syncable=False,  # the Office C5's capture (fixtures/c5-webos25.json)
        media_info=True,  # the Office C5's capture, 2026-10-16
        ime_lengths=True,  # the Office C5 in LG's search, 2026-11-09
        search_links=True,  # the Office C5, 2026-11-09
    ),
    "c5-webos26": Profile(
        key="c5-webos26",
        model="OLED65C5PUA",
        os_version="4.1.0",  # a G5 on webOS 26, HA core #172703
        release_version="11.2.0",  # same capture
        uuid="c5c5c5c5-0000-4000-8000-000000000025",  # the same TV, updated (ASSUMPTION W-UUID-STABLE)
        serial="507ABCD00025",
        wired_mac="a8:23:fe:00:25:01",
        wifi_mac="a8:23:fe:00:25:02",
        wired=False,
        port3000="accept_close",  # a 2026 C6 on 43.21.60, HA core #172703
        wss=True,
        power_state=True,
        screen_off_uri=TVPOWER,
        standby_socket=True,
        blacklist_signature=True,  # HA core #172703, lgpowercontrol v4.4
        software_info=None,  # 401 for an unsigned key, HA core #172703
        pairing_types=("PIN", "PROMPT", "COMBINED", "LGSWITCH-PIN"),  # G5 hello, HA core #172703
        sound_output="external_arc",
        volume_flat=False,
        volume_syncable=False,  # as on webOS 25 (GUESSED); webOS 22 and later send it: aiowebostv PR #790
        media_info=True,  # as on webOS 25 (GUESSED)
        ime_lengths=True,  # as on webOS 25 (GUESSED)
        search_links=True,  # as on webOS 25 (GUESSED)
    ),
}

# Where each simulated behavior comes from (shown by `simulate`, cited in tests).
SOURCES: dict[str, str] = {
    "hello": "HA core #172703 debug log (a G5 on webOS 26); fields for webOS 3.5/6 GUESSED",
    "registration": "aiowebostv 2.0.3 _check_registration; the 403 text from HA core #172703",
    "errors": "aiowebostv _parse_response ('404 no such service or method'); 401 texts from HA core #172703",
    "power states": "lgpowercontrol's virtual TV (observed on an OLED42C35LA); aiowebostv _is_tv_on",
    "shutdown announcement": "aiowebostv PR #833 (ASSUMPTION W-SHUTDOWN-PROCESSING); the pace is GUESSED",
    "wake time": "lgpowercontrol: ~4 s from Active Standby (shortened in tests)",
    "connection info shape": "GUESSED (ASSUMPTION W-MAC-SOURCE)",
    "launch points, inputs, media": "aiowebostv's parsers; lgtv-mcp's fakes",
    "text input (IME), YouTube search links": "the spike on all three TVs, 2026-11-09",
    "picture settings": "webos-picture-tuner's source (one C2, webOS 7); values and error texts GUESSED",
}
