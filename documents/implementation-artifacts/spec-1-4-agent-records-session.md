---
title: 'Story 1.4: The agent records a session on the iPhone, with markers'
type: 'feature'
created: '2026-11-28'
status: 'in-progress'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: 'f9029bd9369ee71112ff79944a8d20bf6f38f4d1'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/documents/planning-artifacts/architecture/architecture-spielberg-2026-11-28/ARCHITECTURE-SPINE.md'
  - '{project-root}/protocol/README.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The agent can see the iPhone (Story 1.3) but can't film with it. Recording still needs a finger on the phone.

**Approach:** The agent drives sessions entirely through MCP:
- `create_session` → `start_recording` / `stop_recording` → `add_marker` → `end_session`.
- The hub core owns the session state, the hub-numbered segments and the manifest model.
- The node runs `camera.configure`, `record.start` and `record.stop`, and reports `part.started` and `part.ended` with frame timestamps.
- The storage adapter writes a schema-valid `manifest.json` by atomic replace after every change.
- The iOS app loses its local Record button (Kamal, 2026-11-28).

## Boundaries & Constraints

**Always:**
- **Protocol first (AD-5):**
  - New schemas in `protocol/messages/`:
    - `camera.configure {width,height,fps,codec}` (hub→node)
    - `record.start {session_id, segment_index, label}` (hub→node)
    - `record.stop {session_id}` (hub→node)
    - `reply {ok:true}` (node→hub, carrying the command's `id`)
    - `part.started {session_id, segment_index, part, filename, start_device_ns}` (node→hub)
    - `part.ended {session_id, segment_index, part, filename, end_device_ns, bytes}` (node→hub)
  - Errors on a command come back as the existing `error` message with the command's `id`.
  - `protocol/manifest.schema.json` holds the session, its devices keyed by `node_id`, the state history, segments → parts, and markers.
  - `protocol/README.md` is updated to match.
- **Core (AD-1, AD-8):** a pure session model.
  - **State:** `idle → armed → recording ⇄ paused → ended …`. Story 1.4 uses create, start, end, and **`armed → ended`** on `end_session` (a cancel with nothing recorded; decided by the agent, filling a gap found in the 1.2 review).
  - **Live set:** core state.
  - **Segments:** a hub-assigned segment index, session-wide. The first `start_recording` opens segment 1. A `stop_recording` that empties the live set leaves the session `recording` (AD-1: an empty live set is legal).
  - **Markers:** `{text, hub_ns}`.
  - **Wrong state:** a call in the wrong state raises `INVALID_STATE`.
  - **Commands:** the core sends them through a `NodeLink` port (an async `command(node_id, msg) -> reply`, with a timeout) and gets no I/O imports.
- **MCP tools:**
  - `create_session(folder, planned_duration_s=14400)` → `{session_id, path, state}`. `session_id` is the hub's local time as `YYYYMMDD-HHMMSS`. It creates `<folder>/<session_id>/`, sends every connected camera an explicit default `camera.configure` (3840×2160, 30 fps, HEVC, or the highest format in its report), and writes the manifest.
  - `start_recording(devices: list[str] | None)` and `stop_recording(devices)` take labels, with `None` meaning every connected camera. Each returns a result per device, `[{device, ok | error}]`. An unknown or offline label returns `DEVICE_OFFLINE`.
  - **Short agent-chosen shots (Kamal, 2026-11-28):** `start_recording` also takes `duration_s` (the hub auto-stops those devices after it; a manual stop cancels the timer; logged as event `record.auto_stop`) and `take` (an optional shot name stored on the resulting parts in the manifest). The final edit is about 3 minutes cut from a 3-hour session, so cameras are mostly off and the agent picks the shots.
  - `add_marker(text)` works only while `recording`.
  - `end_session()` stops every live device first, then moves to `ended`.
  - `get_status()` returns the session state, the live set, the segment, and the devices' recording state.
- **Node (iOS):**
  - Handles `camera.configure` (applies the format and codec, or replies `UNSUPPORTED` if it's outside its report; `INVALID_STATE` while recording), `record.start` and `record.stop`. It replies to each.
  - **Files:** named `<label>_s<NNN>_p<NN>.mov` (AD-8) in the app's Documents folder.
  - **Timestamps:** `start_device_ns` is the first frame's PTS converted to host-time ns (`fileOutput(_:didStartRecordingTo:startPTS:from:)` where available, converted with `CMSyncConvertTime` from the session's `synchronizationClock` to the host clock). Otherwise it's the host time at the start callback, with a note in the code. `end_device_ns` = start + `recordedDuration`.
  - Sends `part.started` and `part.ended`. `hello.recording_state` carries `session_id`, `segment_index` and `part` while recording.
- **Hub manifest:** each part records its filename, `start_device_ns`, `end_device_ns`, `bytes`, and the `hub_ns` at which each event arrived. The device-to-hub clock conversion is Epic 5; keep the raw values.
- **Events (AD-11):** every state change, live-set change, command result, part event and marker goes into the event log.
- **iOS UI:** remove the Record button. The screen shows the preview, the hub status, the recording status (`● REC s001 p01 mm:ss`, or idle) and the zoom stops (pinch and zoom buttons stay).
- **Timing and names (Kamal, 2026-11-28, supersedes the device-ns and AD-8 naming above):**
  - **Timing:** there is no clock sync. Part times are the hub_ns and wall clock when `part.started` and `part.ended` arrive; device ns is optional and stored raw.
  - **Shot names:** `start_recording(devices, name, duration_s?)` takes a required shot `name`. The hub sanitises it and assigns `<name>_<label>_<NN>.mov`, sent in `record.start`. `take` is replaced by `name`.
  - **`clips.csv`:** written atomically next to `manifest.json`.
- **AD-13:** a node that loses the link keeps recording. A hub command never stops a recording that it didn't ask to stop.

**Never:**
- No pause/resume, keypad, screen recording, snapshots, file collection, or `collecting`/`done` (later stories).
- No lens, zoom or lock commands from the hub (Story 1.5).
- The agent never deletes clips.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Happy path | create → start(["iphone17"]) → marker → stop → end | Folder and manifest exist; segment 1 with part `iphone17_s001_p01.mov` and its start/end device ns; marker has hub_ns; state `ended` | N/A |
| Wrong state | `start_recording` with no session, `add_marker` while armed, `create_session` while one is active | `INVALID_STATE` | N/A |
| Unknown device | `start_recording(["redmi"])` | per-device `{device:"redmi", error: DEVICE_OFFLINE}`; others proceed | N/A |
| Node refuses | node replies `error` | per-device error is passed through; the session continues | N/A |
| Node timeout | no reply within the timeout | per-device `DEVICE_OFFLINE` | event logged |
| Cancel | `end_session` while armed | state `ended`, no segments | N/A |
| Manifest | any change | `manifest.json` validates against the schema; written by temp file + rename | the write error is logged and surfaced in `get_status` |

</frozen-after-approval>

## Code Map

- `hub/spielberg/core/session_state.py`: the transition table. Add `(ARMED, END) → ENDED`. `registry.py`: the devices and the per-socket handshake, extended for post-handshake replies and events. `events.py`: the event log. `ports.py`: add `NodeLink` and `Storage`.
- `hub/spielberg/adapters/nodes/ws.py`: after READY it must route `reply`/`error` frames to the pending commands (keyed by `id`) and `part.*` frames to the core. Commands are sent through the open socket.
- `hub/spielberg/adapters/mcp/server.py`: add the tools here (stateless). `hub/tools/fake_node.py`: extend it to answer commands and emit part events (used by the integration test).
- `ios/Sources/Spielberg/HubClient.swift`: currently ignores frames after the handshake; add command dispatch. `CameraController.swift`: owns the movie output, recording, `newClipURL` and the idle-timer handling; add hub-driven start/stop with the given file name and timestamps. `CameraView.swift`: the Record button is removed here.
- Run tests with `env -u PYTHONPATH uv run pytest -q`. Build iOS with `. ~/.local/share/swiftly/env.sh; xtool dev build`. The hub may be running in the background for manual tests; don't kill it unless you're restarting it.

## Tasks & Acceptance

**Execution:**
- [ ] `protocol/` -- the new message schemas, `manifest.schema.json`, and an updated README.
- [ ] `hub/spielberg/core/` -- the session model (state, live set, segments, markers, manifest model), the `NodeLink`/`Storage` ports, and the new transition.
- [ ] `hub/spielberg/adapters/storage/manifest.py` -- validate, then write temp + `os.replace`, and create the session folder.
- [ ] `hub/spielberg/adapters/nodes/ws.py` + `registry.py` -- command send/await with a timeout, and routing of part events.
- [ ] `hub/spielberg/adapters/mcp/server.py` -- the six session tools plus `get_status`.
- [ ] `hub/tools/fake_node.py` + `hub/tests/` -- core tests (state, live set, segments, markers, wrong-state errors, cancel) and an integration test that runs the I/O matrix against the fake node with a temp folder.
- [ ] `ios/Sources/Spielberg/{HubClient,CameraController,CameraView}.swift` -- the commands, part events, AD-8 names, frame timestamps, the Record button removed, and the status line.
- [ ] `hub/tools/session_demo.py` -- a CLI that runs create → start → 10 s → marker → stop → end against the live hub and prints the manifest (dev aid for the phone test).
- [ ] `hub/README.md`, `ios/README.md` -- the session tools and the new screen.

**Acceptance Criteria:**
- Given the iPhone connected to the running hub, when `session_demo.py --folder ~/Videos/spielberg` runs, then the phone records for about 10 s (the status shows REC), and the manifest and `clips.csv` list `test-shot_iphone17_01.mov` with end > start hub times, and the marker.
- Given the iOS app, then no Record button exists, and the status line reflects hub-driven recording.

## Implementation Notes

- Auto-approved (Kamal's standing instruction). Agent decisions:
  - `armed → ended` on cancel.
  - A generic `reply` message for command acks.
  - Labels as device selectors in the MCP tools.
  - Frame PTS via the `startPTS` delegate where available.
  - `session_demo.py` as the phone test driver.

## Spec Change Log

## Review Triage Log

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- all pass.
- `. ~/.local/share/swiftly/env.sh; cd ios && xtool dev build` -- clean.

**Manual checks:**
- Restart the hub, run `xtool dev`, then `uv run python tools/session_demo.py`; check the manifest and that the phone showed REC.
