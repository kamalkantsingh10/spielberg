# Epic 4 Context: 3–4 hour shoots without losing anything

<!-- Compiled from planning artifacts. Edit freely. Regenerate with compile-epic-context if planning docs change. -->

## Goal

Long sessions (3–4 hours, pauses included) must survive dying batteries, full storage, expiring iOS apps, Wi-Fi drops, hub restarts and file-size caps, and nothing may be lost without a warning to the agent first. This epic adds health reporting and threshold warnings, makes recording and session state survive link loss and hub restarts, splits long recordings into ordered parts, and hardens collection so a session is only `done` when every part is verified.

**2026-11-29 changes the planning docs do not yet show:**
- **Fleet:** the Android phones (Realme/Redmi, Samsung) are dropped. The cameras are now:
  - the iPhone 17 Pro and the iPhone 11, both running the iOS app in `ios/`
  - two hub-recorded "local cameras": a Logitech C920 USB webcam (label `webcam`) and an ONVIF/RTSP IP camera (label `ipcam`). They live in `hub/spielberg/adapters/local_cams/`, run in-process, connect to the hub's own `/node` WebSocket on 127.0.0.1, and speak protocol v1.2 exactly like a phone.
  - Wherever a story says "Android", read "local camera" or drop the item.
- **No clock sync:** it was dropped on 2026-11-28 and Epic 5 is dropped entirely. Timing is hub arrival time only.
- **Resumable uploads already exist:** HEAD plus `Content-Range` uploads have been in place since Story 1.7.

## Stories

- Story 4.1: Health status and warnings before anything is lost
- Story 4.2: Recording survives a Wi-Fi drop
- Story 4.3: The hub recovers from a restart mid-session
- Story 4.4: Long recordings split into parts safely
- Story 4.5: Uploads resume, and USB copies count

## Requirements & Constraints

- **Health values:** the agent can read each device's battery, free storage, temperature (thermal state), connection state, audio route and iOS signing expiry through `get_status`.
- **Warnings:** the agent is warned before and during a session about:
  - storage too small for the remaining planned time
  - an iOS app expiring inside the session window
  - a battery that is low and not charging
  - the hub's own session disk running short
  - a master-mic audio route change, such as the DJI mic disconnecting
- **Delivery:** every warning goes into the pollable event log.
- **Thermal:** heat is report-only. There is no automatic thermal management, and the user pauses from the keypad.
- **Link loss:** a camera never stops recording because the link dropped. Recording continues through a Wi-Fi drop and through a hub crash or restart.
- **Hub state after restart:** the hub never orders a stop because it lost its own state.
- **File caps:** a long recording must never fail or truncate at a file-size cap. It continues into ordered parts that the manifest lists, so an editor can join them.
- **Collection:** files are collected from every camera into the session folder. A session reaches `done` only when every part is collected and its hash is verified.
- **iOS limits:**
  - The app runs foreground-only with the screen awake. Collection happens only in the foreground, and the agent is told if the app was backgrounded.
  - The free Apple ID signing expires 7 days after install.
- **Storage estimate:** about 10–13 GB per hour per phone at 4K30 HEVC, or about 0.4 GB per minute on the iPhone. That is 40–52 GB per phone for a 4-hour session.

## Technical Decisions

- **Thresholds live only in the core:**
  - Nodes send raw `health.report` values only: `battery_pct`, `charging`, `free_bytes`, `thermal_state`, `audio_route`, and on iOS `signing_expires_at` (from the provisioning profile, or install + 7 days).
  - The core evaluates thresholds from `hub.toml` against `planned_duration_s`, which `create_session` takes (default 4 h).
  - It evaluates at create, at start and periodically. Storage is judged against estimated bitrate × remaining time.
  - Warnings use the codes `STORAGE_LOW`, `BATTERY_LOW` and `SIGNING_EXPIRING` in the shared error shape `{code, message, device?}`. Nodes never judge thresholds.
- **Local cameras report health too:** for `webcam` and `ipcam` the relevant values are the hub disk they write to (`~/.local/share/spielberg/local-cams/<label>/`) and the connection state. They have no battery or signing.
- **Events:**
  - Every warning, offline event, reconnect and restart is appended to the core event log, which has a monotonically increasing `seq`. `get_events(since_seq)` is the guaranteed delivery path.
  - Today the log is in memory and `seq` restarts at 1, so an agent holding an old cursor silently gets nothing. Cursors must survive a hub restart, through a boot id or a persisted `seq`.
- **Heartbeat and DEVICE_OFFLINE:**
  - Add a handshake timeout and a heartbeat/idle timeout on `/node`, with the interval set in `hub.toml`.
  - A missed heartbeat emits `DEVICE_OFFLINE`, so half-open sockets and phones that drop off Wi-Fi uncleanly no longer stay "connected" forever.
- **Reconnect:**
  - The node's `hello.recording_state` reports `{session_id, recording, segment_index, part}`, and the hub reconciles from it.
  - The node sends the part events it missed after it reconnects, with `age_ms`.
  - If the session was paused or ended while the camera was offline, the hub brings the camera into line with the current state and keeps the manifest consistent. Part of this path already exists: missed events carry `age_ms`, and `pending_restart` restarts offline cameras on reconnect. Extend it rather than duplicating it.
- **Hub restart recovery:**
  - On start, the hub reloads every session whose `manifest.json` is not `done`. That includes `recording`, `paused` and `collecting`.
  - It resumes the session's state, `user_hold` and live set.
  - Today sessions are in memory only, so after a restart an unfinished collection's uploads return 404. A "give up" edge is a candidate for a file that is permanently missing on the camera.
  - The event log notes the restart.
- **Manifest writes:** the core is the only author of `manifest.json`. Writes validate against `protocol/manifest.schema.json` and replace the file atomically (temp file, then rename), so the manifest is never corrupt after a crash.
- **Parts:**
  - Segments are session-wide and hub-numbered. A node may split a segment into parts with the reason `file_cap` or `reconfigure`.
  - The hub names clips `<name>_<label>_<NN>.mov`, and a node split appends `_p2`, `_p3` and reports `part` 2, 3.
  - Part times are the hub arrival times of `part.started` and `part.ended`. Device timestamps are optional and stored raw.
  - The manifest lists segment → parts in order.
- **Local camera clips (2026-11-29):** GStreamer writes them with qtmux robust muxing. The moov sits in reserved space sized for 2 h and is updated every second, so a clip stays playable after a crash. A recording longer than the reserved 2 h needs a part split. That is Story 4.4's real target now that the Android 4 GB cap is gone, along with any iOS size limit.
- **Collection:**
  - Uploads use `PUT /sessions/{id}/files/{filename}` with `Content-Range`, and `HEAD` returns the committed byte count, as defined in `protocol/http.md`. This already exists, so Story 4.5 verifies resume rather than building it.
  - A file is collected once the hub has verified its size and the SHA-256 from `file.complete`.
  - A file copied in over USB is adopted when its size and SHA-256 match the node's part list.
  - Local cameras upload on `collect.request` as a local copy.
  - Nodes never delete recordings.
- **Protocol first:** any new message, such as `health.report`, a heartbeat or new `hello` fields, or any new error code is defined in `protocol/` before the iOS app, the hub and local_cams are changed in the same change. The protocol is currently v1.2.

## UX & Interaction Patterns

- **Monitor page:** each camera's tile on the monitor page (`http://127.0.0.1:8767`) shows battery, thermal state and free storage once health is reported.
- **iOS app:** it shows a visible state when it is backgrounded or permission is denied.

## Cross-Story Dependencies

- **4.1 → 4.2:** the heartbeat and `DEVICE_OFFLINE` in 4.2 build on the health and connection state from 4.1.
- **4.3 and 4.5:**
  - 4.3's reload of sessions from their manifest is also what makes 4.5's collection survive a restart.
  - Event-log cursors that survive a restart belong with 4.3.
- **4.2 verification:** verify on one iPhone and one local camera instead of an Android phone. For the local cameras, a link drop means the hub process itself, so their survival depends on 4.3, since they run inside the hub.
- **Epic 5 (including Story 5.4) is dropped (2026-11-29):** there is no separate rehearsal story; the first real shoot is the rehearsal. It is the end-to-end proof that Epic 4 holds up: every warning raised must have reached the agent before anything was lost.
