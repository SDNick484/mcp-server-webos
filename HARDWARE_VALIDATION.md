# Hardware validation (LG webOS TVs)

Everything in this repo was built away from the TVs. Much of it has since run on all three
(2026-10-14 to 2026-11-10; the tables below record what was seen), and the rest is **verified
against the simulator only** until you run the step that covers it. The simulator (`src/webos_mcp/sim/`) is a
wire-level fake that the real aiowebostv library pairs and connects with; what it answers comes
from other people's captures and from aiowebostv's source, and each step below names the
assumptions it confirms (ids, claims and sources are in `src/webos_mcp/assumptions.py`).

Three TVs, one column each in every table:

| | Bedroom | Family Room | Office |
| --- | --- | --- | --- |
| Model | OLED65C7P-U (2017) | OLED77G1PUA (2021) | OLED65C5PUA (2025) |
| Platform | webOS 3.5 (reports 3.9.3) | webOS 6.0 (reports 6.5.3) | webOS 25 (reports 10.3.1), webOS 26 on offer |
| Firmware HA last saw | 06.10.65 | 03.53.45 | 33.31.61 |

Plan on about an hour and a half for all three. `doctor` points at steps 3, 4, 6 and 11 by
number, so keep the numbering if you edit this file. Tick each cell as you go, and record what
you saw in `assumptions.py` (see "Recording results" at the end).

## What's new and unconfirmed

| Feature | Status | Step |
| --- | --- | --- |
| `pair`: hello first, 60 s for OK on the TV, MACs and certificate saved | verified on hardware (2026-10-16/17, all three TVs; the unanswered-dialog timeout and webOS 26 not yet) | 3 |
| `doctor` (config, ports, hello, session, permissions, Wake-on-LAN, SSDP) | verified against simulator only; on hardware so far: 2026-10-16, G1 and C5 | 4 |
| `webos_get_status`: power, input, now playing, sound output, capabilities | verified against simulator only; on hardware so far (2026-10-17): power states on all three, now playing on the C5, volume owner on all three | 5 |
| `webos_set_power`: off from on only; on by Wake-on-LAN, confirmed | verified against simulator only; on hardware so far (2026-10-17, C5 only): off, and woken from the LXC 2 of 2 | 6 |
| `webos_set_screen` with standbyMode "active" | verified on hardware (2026-10-17, C7 and C5; G1 not yet) | 7 |
| `webos_list_sources` / `webos_select_source` (allow-listed apps, HDMI inputs, never guess) | verified against simulator only; on hardware so far: 2026-10-14/17, C5: apps and an HDMI input | 8 |
| `webos_send_key` (allow-list), `webos_media_control` | verified against simulator only; on hardware so far: 2026-10-17, C5 in Netflix | 9 |
| `webos_set_volume` / `webos_set_mute`: per-TV cap, refused when the receiver owns volume | verified against simulator only; on hardware so far: the refusal, on the C5; the cap not yet | 10 |
| Stale key: one dialog, then needs_pairing; re-pair picked up live | verified against simulator only | 11 |
| A refused registration with a stored key (TV still starting) is retried, not marked as needing pairing | verified against simulator only | 17 |
| Rediscovery by deviceUUID after an address change | verified against simulator only | 11 |
| A refused pointer socket costs only the keys (compat.py) | verified against simulator only | 4 |
| `capture` and the contract tests | verified on hardware (2026-10-16/17, all three TVs captured; contract tests pass) | 1 |
| Streamable HTTP + Cloudflare Access; OpenRC service on Alpine | verified on hardware (2026-10-14, Alpine LXC, Office TV; mobile app not yet) | 13 |
| Log redaction (addresses, MACs, serials, UUIDs; keys always) | verified against simulator only | 4 |
| IME calls and focus detection behind `webos_insert_text` / `webos_delete_text` / `webos_submit_text` | verified on hardware (2026-11-09 by a spike script, 2026-11-10 through the tools; all three TVs) | 14 |
| `webos_search_app` (YouTube search link) | verified on hardware (2026-11-10 through the tool: G1 and C5 show results, C7 refused) | 14 |
| `capture`'s picture-settings reads | verified against simulator only | 15 |
| `webos_get_picture` (picture mode, signal type, settings) | verified against simulator only | 15 |
| aiowebostv 2.0.x: TLS first, existing keys over TLS, unsigned manifest, stale key and reconnects again | verified against simulator only | 16 |
| A TV that announced its shutdown reads as standby (`processing`) | verified against simulator only | 18 |
| `webos_get_status`: `volume_syncable` (does the TV's volume reach the sound device) | verified against simulator only | 19 |

## Before you start

- Each TV on, on the same network as this machine, and its IP address (your router's client
  list, or the TV's network settings). DHCP reservations help, but aren't required.
- The TV in view: steps 3, 7 and 11 put things on screen, or must not.
- The remote for each TV, to accept pairing.

```sh
git clone https://github.com/SDNick484/mcp-server-webos.git && cd mcp-server-webos
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]" && pytest -q        # all green before you start
export WEBOS_CONFIG_DIR=~/.config/mcp-server-webos-validation   # keep this run's pairing apart
```

## 1. Capture the C5 before it takes webOS 26

There is no rollback from webOS 26, and it changes pairing (ASSUMPTION W-SIGNED-403, W-SWINFO-401).
So the C5 gets captured on webOS 25 first, and again after the update.

1. On the C5: Settings > Support > Software Update. Note the version (33.x is webOS 25, 43.x is
   webOS 26; HA can't read it on webOS 26, so trust the TV). Turn **off** automatic updates for now.
2. If it is still on webOS 25: pair it (step 3), then
   `mcp-server-webos capture --tv Office --profile c5-webos25 --out captures/`.
3. Capture the other two the same way after pairing them: `--profile c7`, `--profile g1`.
4. Copy the files into `src/webos_mcp/sim/fixtures/` and run `pytest tests/test_contract.py`.
   A failure there means the simulator claims something the TV doesn't do: fix the profile.
5. Later, let the C5 update, run step 11's "after the update" part, and capture again as
   `--profile c5-webos26`.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| Version noted, auto-update off | n/a | n/a | |
| Captured, contract test passes | captured 2026-10-17 | passes, 2026-10-16 | passes, 2026-10-16 |
| `hello.deviceOSReleaseVersion` (W-HELLO-VERSION) | 3.9.3 | 6.5.3 | 10.3.1 |

## 2. Settings on each TV

Names and menus differ by generation; record the path you actually used.

| Setting | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| LG Connect Apps (webOS 3.x network settings; needed for any control) | | n/a? | n/a? |
| "Mobile TV On" / "TV On With Mobile" / "Turn on via Wi-Fi" (W-WOL) | | | |
| Quick Start+ / Always Ready, as you normally run it (W-STANDBY-SOCKET) | | | |
| Wired or Wi-Fi (W-WOL-PATH) | | | |

## 3. Pairing

```sh
mcp-server-webos pair --host <tv ip> --name "Family Room" --alias G1
```

- The TV shows a pairing request: accept it with the remote. `pair` waits up to 60 s. Note how
  long the TV keeps the dialog up if you don't answer (ASSUMPTION W-PAIR-WINDOW: about 120 s).
- It prints the model, platform and the MACs it will use. Check the MAC against the TV's
  network settings: the *connected* interface must be first (W-MAC-SOURCE).
- Run `pair` again: no dialog should appear the second time (W-REGISTERED-DIRECT; the key is
  sent with the registration).
- `mcp-server-webos doctor`: the session layer says "registered without a dialog" (W-MANIFEST).

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| Dialog appeared; accepted; key saved (W-MANIFEST) | | | |
| Dialog timeout on the TV, if unanswered (W-PAIR-WINDOW) | | | |
| MAC printed = the connected interface (W-MAC-SOURCE) | | | |
| Second `pair` shows no dialog (W-REGISTERED-DIRECT) | | doctor: registered without a dialog | service reconnects without one |

Then the stale-key case, on one TV (the G1 is fine): in the TV's settings, remove this server
from the list of connected/paired devices (or factory-reset its LG Connect pairings), then run
`doctor`.

- The session layer must say the key isn't accepted and that doctor hung up at once.
- **Look at the TV**: the pairing dialog should be gone again within a second or two
  (W-STALE-KEY, W-PROMPT-DISMISS). If it stays up, note for how long.
- Re-pair with `pair` afterwards.

## 4. doctor

```sh
mcp-server-webos doctor             # all TVs; --tv Office for one; --json; --dump DIR
mcp-server-webos doctor --no-redact # addresses shown (keys never are)
```

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| tcp: which ports are open (W-PORTS) | | 3000 and 3001; session on 3000 | |
| Port 3000 on a TLS-only set: refused, or accepts then closes? (W-PORT3000-CLOSE) | n/a | | |
| hello: platform, pairing types | | 6.5.3; PIN, PROMPT, COMBINED | |
| hello: TLS fingerprint; same after a TV reboot? (W-TLS-CERT) | n/a | | |
| session: buttons allowed (W-INPUT-SOCKET) | | yes | |
| session: refused calls (W-SWINFO-401; also W-NOW-PLAYING on the C7 and G1) | getCurrentSWInformation 401, media getForegroundAppInfo 404 (capture) | getCurrentSWInformation 401, media getForegroundAppInfo 404 | getCurrentSWInformation 401 |
| session: connected at all, i.e. no subscription refused (W-SUBSCRIBE) | | yes (one 404, tolerated) | yes |
| deviceUUID unchanged after a TV reboot (W-UUID-STABLE) | | | |
| Log lines redacted (no serial, UUID or key in `--debug` output) | | | |

## 5. Status and pushed state

```sh
mcp-server-webos call webos_get_status tv=Bedroom
```

Change things with the TV's own remote while `mcp-server-webos serve` runs under Claude Code (or
call `webos_get_status` repeatedly): the values should follow within a second.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| power_raw strings seen (W-POWER-STATES) | Active, Screen Off |  | Active, Screen Saver, Active Standby |
| No power_raw, power inferred (W-C7-NO-POWERSTATE) | contradicted: getPowerState answers (capture, 2026-10-17) | n/a | n/a |
| sound_output, with and without the receiver (W-SOUND-OUTPUT) | | | |
| now_playing app and play_state in Netflix, YouTube (W-NOW-PLAYING) | never: no such service (404) | never: no such service (404) | Netflix: playing, paused |
| input label when on HDMI | | | |

## 6. Power off and Wake-on-LAN

```sh
mcp-server-webos call webos_set_power state=off tv=Bedroom
mcp-server-webos call webos_get_status tv=Bedroom     # power: standby (socket up) or off (gone)
mcp-server-webos call webos_set_power state=on tv=Bedroom
```

- Off: with Quick Start+/Always Ready on, does the TV stay reachable in "Active Standby"?
  Off, does the connection close? (W-STANDBY-SOCKET)
- A second `webos_set_power off` must say "unchanged" and send nothing (W-OFF-GUARD).
- On: time from the call to "is on" in `detail` (W-WAKE-TIME). If `warnings` says unconfirmed,
  check step 2's settings, then wired vs Wi-Fi (W-WOL, W-WOL-PATH).
- From the Alpine LXC as well: `doctor` shows the local address the packet goes out from; it
  must be on the TVs' network (the container bridged, not NAT).
- Nothing other than Wake-on-LAN turns a TV on (W-TURNON-DEAD): don't expect `system/turnOn`.
- While waking, a TV may accept the connection and close it (code 1008) before its hello; the server
  retries at once (W-HELLO-1008). The service log now has timestamps: compare the call with "reachable".

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| After off: standby with socket, or gone (W-STANDBY-SOCKET) |  |  | gone after Active Standby (Always Ready off) |
| Second off: unchanged (W-OFF-GUARD) | | | |
| Wakes by WoL from this machine (W-WOL) | | | |
| Wakes by WoL from the LXC |  |  | yes, 2/2 |
| Seconds to awake (W-WAKE-TIME) |  |  | picture ~10 s; server 17-18 s (W-HELLO-1008 bug) |
| Works over Wi-Fi? (W-WOL-PATH) |  |  | wired |

## 7. Screen off and on

```sh
mcp-server-webos call webos_set_screen state=off tv="Family Room"   # sound continues, picture off
mcp-server-webos call webos_set_screen state=on tv="Family Room"
```

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| Off: picture blanks, sound continues (W-SCREEN-OFF) | yes, 2026-10-17 (expected "no screen-off command") |  | yes, with Netflix playing, 2026-10-17 |
| On: picture returns | yes |  | yes |
| power reads screen_off while blank | yes (power_raw "Screen Off") |  | yes |

## 8. Sources

```sh
mcp-server-webos call webos_list_sources tv=Office
mcp-server-webos call webos_select_source source=netflix tv=Office
mcp-server-webos call webos_select_source source=Onkyo tv=Office     # your label for the receiver's input
```

- `mcp-server-webos apps --all-tvs` lists every installed app by group. Compare with the defaults
  in `config.py` (W-APP-IDS), check nothing of LG's lands in "Not allowed yet" and nothing you'd
  want is wrongly "Excluded" (W-SYSTEM-APP-IDS), then `--add` what you want.
- Inputs: id `HDMI_n`, your labels, and switching brings `com.webos.app.hdmiN` to the front
  (W-INPUT-IDS).

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| Default app ids that match (W-APP-IDS) | | | 2026-10-14: 5 of 7 (no plex, spotify) |
| `apps` groups LG's apps as system or excluded (W-SYSTEM-APP-IDS) | | | |
| Inputs listed with your labels (W-INPUT-IDS) |  |  | HDMI_1..4; HDMI_2 'Onkyo Home Theater' |
| webos_select_source confirms an app |  |  | netflix |
| webos_select_source confirms an input |  |  | Onkyo Home Theater |

## 9. Keys and media controls

```sh
mcp-server-webos call webos_send_key key=HOME tv=Bedroom
mcp-server-webos call webos_send_key key=DOWN repeat=3 tv=Bedroom
mcp-server-webos call webos_media_control action=pause tv=Bedroom   # with something playing
```

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| HOME, arrows, ENTER, BACK act (W-KEYS) |  |  | RIGHT (first press after launch lost) |
| pause/play act in Netflix (W-MEDIA-CONTROLS) |  |  | yes |
| pause/play act in YouTube (W-MEDIA-CONTROLS) | | | |

## 10. Volume and the receiver

With the receiver on eARC/ARC, `webos_get_status` should show `volume_owner: "external"`, and
`webos_set_volume` must refuse, naming the receiver. The refusal exists because the TV forwards volume
to the receiver over HDMI-CEC (W-VOLUME-ARC): check that this is really what happens by pressing
volume on the TV's own remote and watching the receiver.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| volume_owner as expected (W-SOUND-OUTPUT) | tv | external | external, webos_set_volume refused |
| TV remote volume moves the receiver's (W-VOLUME-ARC) | | | |
| On TV speakers: webos_set_volume capped at max_volume | | | |

## 11. Reconnects, re-pairing and rediscovery

Run the server (`mcp-server-webos serve --http --insecure-no-auth --bind 127.0.0.1` or under Claude
Code) and watch its log:

- Turn a TV off and on with its own remote: one log line each way, and `webos_get_status` fresh within
  ~10 s of it coming back.
- Stale key while running (as in step 3): **one** dialog on the TV, then `needs_pairing`, and no
  more dialogs however long you wait (W-STALE-KEY). Run `pair` in another terminal: the running
  server reconnects on its own.
- Rediscovery: give a TV a new address (change its DHCP reservation, or set a static IP on the
  TV), wait over a minute with it on. The log should say it was found at a new address, and
  config.json should hold the new one (W-UUID-STABLE, W-SSDP). `mcp-server-webos discover` lists
  what answers SSDP.
- After the C5 takes webOS 26 (step 1): does the old key still work (W-KEY-SURVIVES)? If not,
  `webos_get_status` says needs_pairing; re-pair. Does the TV ever answer with the blacklisted-certificate
  403 (W-SIGNED-403)? It shouldn't: this server never sends a signed manifest.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| Off/on with its remote: noticed within ~10 s | | | |
| Stale key: one dialog only (W-STALE-KEY) | | | |
| Re-pair picked up without a restart | | | |
| Found at a new address (W-UUID-STABLE, W-SSDP) | | | |
| C5 key survives webOS 26 (W-KEY-SURVIVES) | n/a | n/a | |
| No 403 on webOS 26 (W-SIGNED-403) | n/a | n/a | |

## 12. Home Assistant alongside

Home Assistant keeps its own pairing. With both running, change the volume or input from HA's
media player card and from this server: both should see each other's changes, and neither
should drop (W-MULTI-CLIENT).

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| Both connected at once (W-MULTI-CLIENT) | | | |

## 13. HTTP and the Alpine service

In the Alpine LXC:

```sh
sh deploy/alpine/install.sh
su -s /bin/sh mcp-webos -c 'WEBOS_CONFIG_DIR=/var/lib/mcp-server-webos /opt/mcp-server-webos/venv/bin/mcp-server-webos pair --host <ip> --name "Family Room"'
vi /etc/mcp-server-webos/env      # HTTP and Access settings (port 8715, path /webos/mcp)
rc-update add mcp-server-webos default && rc-service mcp-server-webos start
```

Then set up Cloudflare as in the README's "Setting up Cloudflare": the Access application for all
of `mcp.example.com` with Managed OAuth, and a route for `^/webos/` on the tunnel. Its
cloudflared ran as a Docker container in the same LXC, so the route is `http://192.0.2.10:8715` and
`MCP_HTTP_BIND=192.0.2.10`; `MCP_PUBLIC_HOSTS` must be set.

| Check | Result |
| --- | --- |
| Service starts, `/healthz` answers | 2026-10-14: yes (Alpine LXC, bound to its LAN address) |
| Through Access from Claude Code | 2026-10-14: yes, after the two fixes below |
| Through Access from the Claude app connector | 2026-10-14: yes (`webos_list_tvs`, `webos_list_sources` on Office TV) |
| Through Access from the mobile app | |
| doctor as the service user passes for all three TVs | |
| Wake-on-LAN from the LXC (step 6) | 2026-10-17: Office C5, 2 of 2 |

What it took on 2026-10-14, in the order it showed up (the README's "When it doesn't connect"
table has all of them):

1. A route to `http://localhost:8715` gave HTTP 502: cloudflared is a container, so `localhost`
   was the container. Fixed by routing to, and binding on, the LXC's address.
2. Then HTTP 421, `Invalid Host header: mcp.example.com`: `MCP_PUBLIC_HOSTS` was missing from
   the env file.

## 14. Text input and app search

First seen 2026-11-09 with a throwaway spike script (not in the repo) that made the same SSAP calls
the tools now make; the tools themselves ran through the MCP layer on 2026-11-10 (last table row). With the TV on LG's
search box (the magnifier), then on YouTube's search screen:

```sh
mcp-server-webos call webos_get_status tv=Office                     # text_input, app_search in capabilities
mcp-server-webos call webos_insert_text text=hello tv=Office         # in LG's search: no warning on the G1/C5
mcp-server-webos call webos_delete_text count=2 tv=Office
mcp-server-webos call webos_insert_text "text=lofi beats" replace=true tv=Office
mcp-server-webos call webos_submit_text tv=Office                    # the results
mcp-server-webos call webos_insert_text text=hello tv=Office         # now in YouTube's search: refused
mcp-server-webos call webos_search_app app=youtube "query=lofi beats" tv=Office
```

- registerRemoteKeyboard's first reply says whether a system text field has focus (W-IME-FOCUS).
  Apps with their own keyboard never have one, and the IME calls answer "ok" there while typing
  nothing (W-IME-TEXT), so the refusal is what keeps the agent from believing it typed.
- The field's reported length confirms each change (W-IME-LENGTH).
- YouTube opens results for `https://www.youtube.com/tv?q=` (W-YOUTUBE-SEARCH). `#/search?q=` and
  `/results?search_query=` opened an unrelated video on the G1.
- On the G1 (2026-11-10), the first try at LG search left YouTube in front and the keyboard
  subscription answered with no `currentWidget`, so every text tool refused; from Home, then
  Search, the field had focus and all four calls went through. If they refuse when you think
  you're in LG search, start from Home.
- The C5's connection on 3001 sometimes hung more than 8 s before the hello (about 1 call in 10,
  2026-11-10), and `call`, which connects afresh each time, then reports "isn't answering". Seen
  only on text calls (webos_get_status: 0 of 8), but it hung before anything was sent, so the call itself
  can't be the cause. Run the call again.
- Still open: whether holding the subscription (only for the length of a call) affects the TV's own
  on-screen keyboard for someone using the remote at the same time; and webOS 4 and 5, which are
  between the C7 that ignores search links and the G1 that honors them.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| LG search reports focus true (W-IME-FOCUS) | 2026-11-09 yes | 2026-11-09 yes | 2026-11-09 yes |
| YouTube search reports no focus (W-IME-FOCUS) | focus false | no currentWidget | focus false |
| Netflix search reports no focus (W-IME-FOCUS) | | focus false | |
| insert, delete, replace, Enter in LG search (W-IME-TEXT) | all, seen on screen | all, seen on screen | all, seen on screen |
| IME calls in YouTube/Netflix type nothing, answer true (W-IME-TEXT) | YouTube | YouTube, Netflix | YouTube |
| Field length pushed after each change (W-IME-LENGTH) | no (only hasSurroundingText) | 5, 3, 9, 10 | 5, 3, 9, 10 |
| Enter pushes focus false (W-IME-LENGTH) | yes | yes | yes |
| YouTube `tv?q=` link shows results (W-YOUTUBE-SEARCH) | no, YouTube home | yes | yes |
| YouTube `v=<id>` link plays the video | no, even from a cold launch | yes | |
| The tools through `call` | 2026-11-10 all, "unconfirmed" warnings as designed; refusals on HDMI1 and for webos_search_app | 2026-11-10 all, no warnings; refusal in YouTube; webos_search_app results | 2026-11-10 insert, delete, submit; replace only into an empty field; refusals on Home and in YouTube; webos_search_app results |

## 15. Picture settings (read only)

Nothing about reading them has been seen on these TVs. Do the C5 on webOS 25 first, before it
takes webOS 26: there is no rollback.

With the TV on and something playing:

```sh
mcp-server-webos capture --tv Office --profile c5-webos25 --out captures/
mcp-server-webos capture --tv "Family Room" --profile g1 --out captures/
mcp-server-webos capture --tv Bedroom --profile c7 --out captures/
```

Each file has one `settings/getSystemSettings` entry per question, with what was sent in
`request` and `type` saying `response`, `error` (the TV said no), or `no_answer`:

- Does any answer at all? A 401 on every one means the TV doesn't share its settings (W-PICTURE-READ).
- The two long lists, against the single keys: is a list refused when one of its keys is
  (W-PICTURE-ALL-OR-NOTHING)? If every key answers alone, the captures can't tell.
- `truMotionMode` alone, with and without `current_app` (W-TRUMOTION-APP).

Then copy the files into `src/webos_mcp/sim/fixtures/` (replacing the older capture of that TV)
and run `pytest tests/test_contract.py`: a failure there means the simulator claims something
the TV doesn't do.

Then, for each TV, play something in SDR, then HDR, then Dolby Vision, and each time compare with the TV's own picture menu:

```sh
mcp-server-webos call webos_get_picture tv=Office
```

- `picture_mode` is the mode the menu shows, and `signal` matches what is playing (W-PICTURE-SIGNAL).
  Write down the TV's mode names; a mode the rule gets wrong is the thing to catch.
- The values in `settings` match the menu.
- `unavailable` may differ between SDR, HDR, and Dolby Vision: note any difference. A running server
  learns the keys again when the app, input, or signal type changes.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| SDR: mode, signal and values match the menu (W-PICTURE-SIGNAL) | | | |
| HDR: mode, signal and values match the menu (W-PICTURE-SIGNAL) | | | |
| Dolby Vision: mode, signal and values match the menu (W-PICTURE-SIGNAL) | | | |
| `unavailable` in SDR, HDR, Dolby Vision | | | |
| Picture settings are shared (W-PICTURE-READ) | | | |
| Keys refused alone | | | |
| A list with a refused key is refused (W-PICTURE-ALL-OR-NOTHING) | | | |
| truMotionMode needs current_app (W-TRUMOTION-APP) | | | |
| Contract test passes with the new capture | | | |

## 16. aiowebostv 2.0.x

The library under everything here went from 0.10 to 2.0.3, so this step runs the connection again on all
three TVs. Do it before a release is cut. Use the config directory the service uses, or a copy of it: the point
is the pairings that exist. On the C5, run it on webOS 25 first, and again on webOS 26 if it has taken it.

```sh
mcp-server-webos doctor --tv "Family Room"            # before pairing again: note the session line and its hint
mcp-server-webos pair --host <tv ip> --name "Family Room"
mcp-server-webos doctor --tv "Family Room"            # after
time mcp-server-webos check --tv Bedroom              # three times; the C7
```

1. **Existing key, no dialog.** Run `check` for each TV and watch the screen: no dialog, and "power on". For
   the G1 this is the first time its key goes over port 3001 (W-TLS-UNPINNED). If a dialog appears, the key
   does not carry over: note it, and pair again.
2. **Which port.** `doctor`'s session line says it: 3001 on the G1 and the C5, 3000 on the C7 (W-PORTS).
3. **The C7's port 3001.** `doctor`'s tcp line says "closed" for 3001 either way, so go by time: a refusal is
   immediate, and a silent port adds 2 s to every connect (W-WSS-ATTEMPT). If `check` takes over 2 s, note how long.
4. **The G1's certificate.** Before pairing again, `doctor` says "on TLS without a saved certificate" and gives the
   `pair` command. `pair` says "on port 3001" and that the certificate is saved; after it the remark is gone.
5. **A stale key still fails fast.** As in step 3, remove this server from the TV's paired devices and run
   `doctor`: it hangs up at once, the dialog goes away within a second or two, and a running server shows
   `needs_pairing` with no second dialog (W-STALE-KEY, W-PROMPT-DISMISS). Pair again afterwards.
6. **Off, on, and back.** `webos_set_power` off, then on (W-WOL), with a server running: it reconnects by
   itself, on the same port as before. On the G1 after pairing again, an error about "no TLS certificate (plain
   port 3000)" while it wakes means port 3000 came up before 3001: note it, and whether the next attempt connects.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| webOS version this ran on | | | |
| Existing key: connects, no dialog (W-MANIFEST, W-TLS-UNPINNED) | | | |
| Session port (W-PORTS) | | | |
| Seconds for a connect; 3001 refuses or is silent (W-WSS-ATTEMPT) | | n/a | n/a |
| doctor before pairing again: no saved certificate (W-TLS-UNPINNED) | n/a | | n/a |
| doctor after pairing again: nothing about the certificate (W-TLS-CERT) | n/a | | |
| Stale key: fails fast, dialog gone, one dialog only (W-STALE-KEY, W-PROMPT-DISMISS) | | | |
| Off, Wake-on-LAN, and reconnected (W-WOL, W-HELLO-1008) | | | |
| webOS 26: no 403 (W-SIGNED-403) | n/a | n/a | |

## 17. Cold start with the server running

A TV a few seconds into booting can refuse a good key with `400 prevent registering your device with TV`
(W-REG-BOOTING, reported for a C8; none of these three has been seen doing it). The server should show that
text and try again, never `needs_pairing`.

With the server running and its log open, do this for each TV, twice:

1. Turn the TV off with its remote, wait a minute, and turn it on.
2. The full case: unplug it at the wall (or switch off the power strip), wait a minute, plug it in, and turn it on.

While it starts, call `webos_get_status` every few seconds, and search the log afterwards:
`grep -i "refused the registration" /var/log/mcp-server-webos/server.log`. No pairing dialog should appear,
and the TV should end up reachable without `pair`.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| Off/on with its remote: a refusal seen? Its exact text (W-REG-BOOTING) | | | |
| Cold start from the wall: a refusal seen? Its exact text | | | |
| Reachable again without `pair`, and no dialog | | | |

## 18. A shutdown is read as soon as it is announced

During a shutdown webOS keeps reporting "Active" and says what is happening in `processing`
(W-SHUTDOWN-PROCESSING). Record what your TVs push. Run the G1 and the C5; the C7 too, because webOS 3.5
is reported never to leave "Active" and it does answer `getPowerState`.

```sh
mcp-server-webos serve --http --debug 2>power.log       # terminal 1: watches, and logs every push
date +%T.%N; mcp-server-webos call webos_set_power state=off tv="Family Room"   # terminal 2
grep -nE 'processing|"state"|reachable ->' power.log    # afterwards
```

Times: from the `date` line to the first push with a shutdown phrase (that is how long "on" outlasted the
command), and to "Active Standby", "Suspend", or "reachable -> unreachable" (how long it would have without
this change). Then run it once more with the TV's own remote, without the `call`.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| processing values seen, in order (W-SHUTDOWN-PROCESSING) | | | |
| state while they arrived ("Active" or "Screen Saver") | | | |
| Seconds "on" outlasted the command | | | |
| Seconds to standby state or the drop | | | |
| call says "is off", no "unconfirmed" warning | | | |
| Screen saver starting still reads as on | | | |

## 19. Does the TV's volume reach the sound device

`webos_get_status` reports `volume_syncable`: what the TV says about passing a volume level on to the sound
device (W-VOLUME-SYNCABLE). For each TV, read it twice, once with sound on the TV's own speakers and once
with the receiver on eARC/ARC, and change the output with the TV's remote.

```sh
mcp-server-webos call webos_get_status tv="Family Room"
```

With the receiver, press volume on the TV's own remote a few times and watch the level on the receiver's
display, not the TV's on-screen bar. Write down the field and whether the receiver's level moved. Expected from
aiowebostv PR #790 and the captures: null on the C7 and the G1, and `false` on the C5. `webos_set_volume` must
still refuse with the receiver, whatever the field says.

The remote sends steps and `webos_set_volume` sets a level, and the upstream account of the field is about
setting a level, so the keys may move a receiver that reads `false`. To test the level itself, set
`"volume_owner": "tv"` for that TV, restart the server, call `webos_set_volume` with a quiet level, watch the
receiver, and then put `volume_owner` back and restart.

| Check | Bedroom C7 | Family Room G1 | Office C5 |
| --- | --- | --- | --- |
| volume_syncable on TV speakers (W-VOLUME-SYNCABLE) | | | |
| volume_syncable with the receiver on eARC/ARC (W-VOLUME-SYNCABLE) | n/a | | |
| With the receiver: the remote's volume keys change its level | n/a | | |
| With the receiver: webos_set_volume still refused | n/a | | |
| With volume_owner "tv": webos_set_volume moves the receiver's level | n/a | | |

## Recording results

For each assumption a step confirmed or contradicted, change its `status` in
`src/webos_mcp/assumptions.py` to `"hardware-verified"` or `"hardware-contradicted"`, and say what
you saw, and on which TV, in `note`. Update the matching row of the README's verification table
(`pytest tests/test_assumptions.py` fails until they agree). A contradicted claim usually means a
change to the simulator profile and to the code that relies on it, in the same commit.
