# Changelog

## [Unreleased]

### Added

- `webos_get_status` reports `volume_syncable`: whether the TV says a volume level set on it is passed on to the sound device (`true`, `false`, or `null` where it doesn't say). When it is `true` and the volume belongs to the receiver, the limitation says how to opt in with `"volume_owner": "tv"`. The refusal of volume and mute is unchanged. Verified against the simulator only.

### Security

- A TV that answers on both ports (the G1) now gets its client key over TLS on port 3001 instead of unencrypted on port 3000: aiowebostv 2.x tries 3001 first. A TV paired before this has no saved certificate, so only its deviceUUID is checked, as before; `doctor` says so, and running `pair` again saves the certificate. The server never adopts one by itself.
- `pair` registers only on a connection that shows the certificate its first hello saw, so a slow port 3001 can't turn a TLS pairing into an unencrypted one or drop a saved certificate.
- The registration manifest stays the unsigned one. aiowebostv 2.x sends LG's signed manifest first, which would give the client key permissions this server never uses, and which webOS 26 refuses.

### Fixed

- A paired TV that answers the registration with an error, as one that is still booting can (`400 prevent registering your device with TV`), is tried again instead of being marked as needing pairing. `webos_get_status` and `doctor` show the TV's text. A refusal while pairing, or after the TV asked to pair, still ends the attempts. Verified against the simulator only.
- A stored key the TV refuses is recognized even when the attempt ends while the pairing dialog is up (the TV closes the connection, `webos_get_status`'s 3 s run out, or the call is cancelled). Before, that read as "no answer", and the next attempt showed the dialog again.
- Connection errors in tool results, `check`, `apps`, `pair`, `capture`, and `doctor` are in this server's words, never the library's text, which holds the TV's address.
- A TV that has announced its shutdown reads as `standby`, not `on`. webOS keeps reporting "Active" and puts the news in `processing`, so for a few seconds `webos_get_status` said "on", and `webos_set_power` off could come back "unconfirmed: it still reports being on". `power_raw` still shows the TV's own string. A shutdown the TV aborts reads as `on` again. Verified against the simulator only.
- Shutdown is bounded: TVs are stopped all at once instead of one after another, and a disconnect that does not finish is given up after 3 s. Before, several TVs, or one that stopped answering, could outlast the service's 15 s stop window and end in SIGKILL (#18).

### Changed

- aiowebostv is now `>=2.0.3,<2.1` (was `>=0.9.2,<0.11`). Its fixes cover failures this server can hit: a disconnect that can't hang, requests that fail at once when the TV closes the connection, and a malformed message that no longer drops the connection. It adds one dependency, `wakeonlan` (pure Python), which this server doesn't use. What changes here: port 3001 is tried before 3000, also by `pair`, `discover`, and the search for a TV that moved; an attempt against a TV that is off takes about 4 s instead of 2; and a TV with only port 3000 may take up to 2 s longer to connect. Verified against the simulator only.
- `pair` says which port the session is on, and whether the certificate was saved.
- The minimum `mcp` is now 2.4 (was 2.3), the release the tests run on, so an upgrade of an existing install moves to it. The minimum PyJWT is now 2.15 (was 2.10): older versions can raise a `RecursionError` in the key lookup of the Cloudflare Access check (GHSA-42vr-xj54-vc7v).

## [0.2.0] - 2026-12-22

### Security

- The client key is sent only to a device that shows the TLS certificate `pair` saw (`cert_sha256` in `config.json`), and a new address is adopted only when the device there shows it too. Before, a changed certificate was a warning after the key had been sent. If a firmware update or a reset changes a TV's certificate, the TV shows as unreachable with the `pair` command to run, and a running server picks the new pairing up. A TV on plain port 3000 has no certificate; for it the check is still the deviceUUID alone.

### Changed

- Python 3.11 is no longer supported: `requires-python` is `>=3.12`, and CI drops the 3.11 leg. The aiowebostv 2.x line needs 3.12, and keeping 3.11 in the package metadata would let pip on 3.11 resolve only the older 0.10.0 release.
- CI's `wheel-smoke` job no longer runs on macOS: its hosted runners are so often unavailable that the job sits queued and holds up the PR. It now runs on Linux and Windows only.
- The Alpine service starts the server with `python -m webos_mcp` from the venv beside `run.sh`, and the init script uses `/opt/mcp-server-webos/current` when it exists (release mode). A plain `install.sh` install behaves as before.
- The server instructions say that a universal remote hub (Harmony or Sofabaton) may run a TV: before a power or input change the model checks each hub server's device list and uses the hub's activity or power-off when a hub runs the TV. In mcp-server-shared's routing eval, models sent every "turn off the TV" request for a TV under a hub to `webos_set_power` without this, and to the hub with it.
- **Service tokens are refused unless listed.** A Cloudflare Access service token now gets 403 unless its client ID is in the new `MCP_ALLOWED_SERVICE_TOKENS`, and an admitted one (an automated caller) may use only the tiers in `MCP_AUTOMATION_TIERS` (default `read,power-off`). People and local callers are unaffected.
- `remote.py` synced from mcp-server-shared f4719e3 (per-tool authorization), with `ratelimit.py`.
- `tools/list` is smaller: input schemas leave out generated titles and give optional arguments as plain types, and descriptions drop the `<use_case>`/`<important_notes>` wrappers and hard line wraps (`trim_tools`, synced from mcp-server-shared 6f34e07). The arguments each tool accepts are unchanged.

### Added

- `webos_get_picture(tv)` (tier `read`): the picture mode, the signal type from the mode's name (SDR, HDR or Dolby Vision), and a fixed list of picture settings, with the ones the TV wouldn't give in `unavailable`. It changes nothing, and works in a dry run. A TV that refuses every setting with 401 or 404 gets an error and a `picture` entry in `webos_get_status`'s limitations. Verified against the simulator only.
- `capture` also records what each TV answers to reads of its picture settings (the whole key list, each key alone, and `truMotionMode` with and without `current_app`), with the payload it sent; the contract test replays the payload and compares the fields inside `settings`. A request the TV doesn't answer is recorded as `no_answer`, and a connection lost partway ends the capture instead of being written down as a refusal. The simulator answers these requests. Nothing about them has been seen on a TV.
- Continuous deployment with [ha-deploy](https://github.com/SDNick484/ha-deploy)'s release mode: `deploy/app.toml` (the manifest), `deploy/release/build.sh` (an unprivileged build of one release), and a CI `release` job (`deploy/release/rehearse.sh`) that runs a real adopt, deploy, and rollback in an Alpine container. `python -m webos_mcp` now runs the command line.
- CI `audit` job: pip-audit scans the runtime dependencies for known vulnerabilities on every push, PR, and weekly run.
- `deploy/docker/`: the container now runs as a non-root user with `ENTRYPOINT` plus `CMD ["serve", "--http"]`, keeps `config.json` and `keys.json` in a `/data` volume, and has a healthcheck; new `.dockerignore`, `smoke-test.sh`, and a CI `docker` job that builds it and checks it serves.
- `GET /webos/mcp/healthz`, the health check under the MCP path (the only one a tunnel routing `/webos/mcp` reaches), and both health routes report the installed `commit` and `repo` from `/opt/mcp-server-webos/COMMIT`, which `deploy/alpine/install.sh` now writes (pinning the default source to `main`'s current commit first). `remote.py` and the new `deploy/alpine/commit.sh` synced from mcp-server-shared a48209b; the install needs `git`.
- Every tool has an authorization tier: `read` (`webos_list_tvs`, `webos_get_status`, `webos_list_sources`), `power-off` (`webos_set_power` and `webos_set_screen` with `state="off"`) or `everyday` (the rest, and those two with `state="on"`). No tool is `costly`, so none asks for confirmation.

- `initialize` reports the package version as `serverInfo.version` (it was empty), so a bug report says which build answered.
- `webos_get_status` with no TV configured adds a `hint` saying how to pair one, instead of an empty list alone.
- `scripts/smoke_stdio.py`: launches an installed server over stdio as an MCP client does and checks the first exchange. CI's new `wheel-smoke` job runs it against the built wheel on Linux, macOS and Windows; the release workflow runs it before publishing.
- Issue templates: a bug report and a hardware report.

### Documentation

- README: tool names carry their `webos_` prefix (as they have since 0.1.0), so `call` examples work; the status reflects the hardware runs from 2026-10-14 to 2026-11-10; Claude Desktop and Claude Code configs using `uvx`.
- HARDWARE_VALIDATION.md: no `hardware-free` branch to check out; the feature table and platform versions reflect what has run on the three TVs.
- W-INPUT-IDS is hardware-verified (Office C5, 2026-10-17).

## [0.1.0]

First release on PyPI.

### Added

- MCP server for LG webOS TVs over SSAP (`aiowebostv`): status, power, screen off, sources and allow-listed apps, keys, media control, bounded text entry and in-app search, volume and mute, for several TVs at once, never guessing between them.
- CLI: `serve` (stdio, or `--http` behind Cloudflare Access), `pair`, `check`, `apps`, `discover`, `doctor`, `capture`, `call` and `simulate` (C7, G1 and C5 profiles, no hardware needed).
- `deploy/alpine/`: OpenRC service and install script.
