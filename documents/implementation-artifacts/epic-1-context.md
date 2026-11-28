# Epic 1 Context: The agent films with the iPhone 17

<!-- Compiled from planning artifacts. Edit freely. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Give the cameraman agent working hands and eyes on one phone, end to end. The agent finds the iPhone 17 and sees what it can really do. It checks framing with a snapshot, sets lens, zoom and locks (also mid-recording), records a session with markers, and ends with every clip plus a valid `manifest.json` in one session folder. Along the way the epic builds the shared foundation: `protocol/` (wire and manifest schemas), the hexagonal hub daemon with its MCP tools, and the native iOS app. It starts by proving that the Linux-based xtool toolchain can build a 4K camera app with a mid-recording lens switch, before anything else depends on it.

## Stories

- Story 1.1: iPhone camera app records 4K with a mid-recording lens switch
- Story 1.2: Hub daemon accepts nodes over the shared protocol
- Story 1.3: The iPhone joins the hub and reports what it really can do
- Story 1.4: The agent records a session on the iPhone, with markers
- Story 1.5: The agent changes lens, zoom and locks, even mid-recording
- Story 1.6: The agent checks framing with a snapshot
- Story 1.7: The session ends as one folder with clips and a manifest

## Requirements & Constraints

- **Capabilities are real:** the phone reports only lenses, zoom range, formats, fps, locks and audio inputs that actually work. Anything outside the report, and any lock that fails, returns `UNSUPPORTED`. Nothing is faked or silently substituted.
- **Mid-recording changes:** lens, zoom and locks never stop the clip. Resolution, fps and codec changes while recording return `INVALID_STATE`, and the recording is left alone.
- **Snapshots:** low-res JPEG, available idle or recording, with no gap or dropped segment in the recording.
- **Sessions:** the agent picks the folder and can start and stop recording, add markers with hub timestamps, and end the session. Calls in the wrong state return `INVALID_STATE`.
- **Media:** 4K target (3840×2160, 30 fps, HEVC, with audio), falling back to the highest format the phone reports. Full-quality video stays on the phone during the shoot; only control, status and snapshots cross Wi-Fi.
- **iOS limits:** the app stays in the foreground with the screen awake (idle timer disabled, UI dimmed), because iOS stops capture in the background or on lock. Free Apple ID: 7-day expiry, at most 3 sideloaded apps, installs over USB.
- **Collection:** after the session ends, every part lands in the session folder, verified by size and SHA-256. The phone never deletes its copy.
- **Keep it light:** this is a personal project. Unit-test the pure hub core and skip heavy test protocols.

## Technical Decisions

- **Monorepo:** `protocol/`, `hub/` (a Python 3.12 uv project using system PyGObject), `ios/` (a SwiftPM app built with xtool 1.24.x; Swift 6.3+, iOS 17.0 target) and `android/` (later epics). Greenfield, with no template.
- **Protocol first:** every hub-node message and the manifest have a JSON Schema in `protocol/`, and the HTTP contract lives in `protocol/http.md`. A message change goes into `protocol/` in the same change as every implementation it affects. Envelope: `v`, `type`, `id`. The first frame is `hello {v, node_id, label, app_version, recording_state}`, and an unsupported major `v` is rejected with `UNSUPPORTED` and logged.
- **Hexagonal hub:** `hub/spielberg/core/` holds the state machine, live set, segment registry, event log and manifest model, with no I/O imports. Ports are in `core/ports.py` (`NodeLink`, `Storage`, `Clock`, ...). Adapters are in `adapters/{mcp,nodes,storage,...}`.
- **Daemon:** one `systemd --user` process (`spielberg-hub.service`, `After=graphical-session.target`). MCP runs over Streamable HTTP on `127.0.0.1` only, with no transport session state (cursors such as `since_seq` go in tool arguments). The node WebSocket `/node` and the HTTP routes share the LAN port set in `~/.config/spielberg/hub.toml`. The hub advertises `_spielberg._tcp` over mDNS.
- **Phones are clients only:** they find the hub via mDNS and open one WebSocket carrying JSON commands, replies (correlated by `id`) and events. Binaries go over HTTP: `PUT /sessions/{session_id}/files/{filename}` (resumable with `Content-Range`; `HEAD` returns the committed bytes) and `PUT /snapshots/{request_id}`. A file counts as collected after `file.complete` with its SHA-256 has been verified.
- **State machine (core only):** `idle → armed → recording ⇄ paused → ended → collecting → done`. Multi-device commands are not atomic and return `[{device, ok | error}]`. `create_session` sends an explicit default `camera.configure`. `ended` moves to `collecting` automatically (`auto_collect`), and `collect_files` is the manual trigger and retry.
- **Manifest:** only the core writes it. The storage adapter validates against `protocol/manifest.schema.json`, then writes a temp file and renames it, after every change.
- **Segments and parts:** the hub assigns segment indexes for the whole session. A node may split parts (reason `reconfigure` or `file_cap`). Files are named `<label>_s<NNN>_p<NN>.<ext>`, for example `iphone17_s001_p01.mov`. A part's `start_device_ns`/`end_device_ns` are the presentation timestamps of its first and last written frames.
- **Time:** `hub_ns` is the hub's `CLOCK_MONOTONIC` in int64 nanoseconds. iOS declares `device_clock` as host time (via `CMSyncConvertTime`). Only the hub converts device times to hub times. Full sync comes in Epic 5.
- **Errors:** `{code, message, device?}` with codes `USER_PAUSED`, `UNSUPPORTED`, `DEVICE_OFFLINE`, `INVALID_STATE`, `STORAGE_LOW`, `BATTERY_LOW`, `SIGNING_EXPIRING`, `PERMISSION_DENIED`. New codes are added in `protocol/`.
- **Events:** the core appends to an ordered log with increasing `seq`. `get_events(since_seq)` is the guaranteed delivery path.
- **Identity:** a UUIDv4 `node_id` is persisted on first launch and must survive reinstalls (weekly re-sign), together with the user-set `label` (`iphone17`). The hub and manifest key devices on `node_id`, and file names use `label`.
- **iOS camera:** use a virtual multi-lens device with `AVCaptureMovieFileOutput` primary-constituent switching for lens and zoom changes. Never swap the capture input while recording, because that stops the file. "2x" is a sensor crop; there is no telephoto lens.
- **iOS plist via `xtool.yml`:** `NSCameraUsageDescription`, `NSMicrophoneUsageDescription`, `NSLocalNetworkUsageDescription`, `NSBonjourServices: [_spielberg._tcp]`. No multicast entitlement is needed. Watch for xtool issue #352 (an entitlement silently dropped) and occasional Apple ID login breakage.
- **Conventions:** MCP tools are snake_case and verb-first (`list_devices`, `configure_camera`, `get_snapshot`, `create_session`, `start_recording`, `stop_recording`, `add_marker`, `end_session`, `collect_files`, `get_events`). Wire types are dotted `noun.verb` (`camera.configure`, `record.start`, `part.started`, `settings.changed`, `file.complete`). JSON fields are snake_case. `session_id` is `YYYYMMDD-HHMMSS`. The hub logs structured JSON lines to journald.

## UX & Interaction Patterns

- The iOS app (Story 1.1, built) has preview, a Record button (test control only), hardware-derived zoom-stop buttons and pinch-zoom, and keeps the screen awake. It asks for camera and mic permission once.
- **Decision (Kamal, 2026-11-28):** Story 1.4 removes the local Record button. Once hub control works, recording is hub-only, and the screen shows preview, hub connection and recording status, and the current zoom.
- **Device:** the main phone is an **iPhone 17 Pro** (iPhone18,1, iOS 27.2). It has a 4× telephoto, and the app uses `builtInTripleCamera` first. Zoom stops: 0.5×, 1×, 2× (crop), 4× (tele), 8× (crop). The capability report in 1.3 should list these.
- When local-network permission is denied, the app shows a visible "network permission denied" state, never a silent failure.
- Collection runs in the foreground only on iOS.

## Cross-Story Dependencies

- 1.1 comes first: it proves xtool, plist pass-through, 4K HEVC and the lens switch. Its lessons go in `ios/README.md`.
- 1.2 creates `protocol/` (hello, capability report, error schemas, an `http.md` stub) and the hub skeleton. Every later story extends these.
- 1.3 builds on 1.1 and 1.2. Stories 1.4 to 1.7 need the connected iPhone from 1.3.
- 1.6 fills in the snapshot route in `protocol/http.md`, and 1.7 adds the file-upload contract.
- Later epics build on this core: Epic 2 (keypad `user_hold`, screen pseudo-device), Epic 3 (Android reuses `protocol/`; the iPhone 11 reuses this app), Epic 4 (health, link-loss survival, resumable uploads) and Epic 5 (clock offsets). Keep the state machine and manifest model open to these additions.

## Decision update (2026-11-28, Kamal)

- **No clock sync:** clip times are hub time when each phone reports start and stop.
- **Shot names:** the agent picks each shot's name; files are named `<name>_<label>_<NN>.mov`, plus a `clips.csv` for the editor.
- **Short shots:** `start_recording(..., duration_s)` auto-stops.
- **Epic 5:** Stories 5.1–5.3 are dropped.
