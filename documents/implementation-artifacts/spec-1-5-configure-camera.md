---
title: 'Story 1.5: The agent changes lens, zoom and locks, even mid-recording'
type: 'feature'
created: '2026-11-28'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '485e1de1bca27116b2235847721af018861f9adc'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/protocol/README.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The agent can start and stop shots (Story 1.4), but it can't reframe. Lens, zoom and locks are only reachable by touching the phone.

**Approach:**
- One MCP tool, `configure_camera`, changes lens, zoom, locks and format on a named camera.
- The hub checks every request against the phone's capability report before sending anything.
- The phone applies lens, zoom and locks without stopping a recording.
- Every applied change, including zoom taps on the phone itself, becomes a timestamped `settings.changed` fact in the manifest and the event log.

## Boundaries & Constraints

**Always:**
- **MCP tool:**
  ```
  configure_camera(device: str, lens: str|None, zoom: float|None, zoom_duration_s: float=1.0,
                   focus_lock: bool|None, exposure_lock: bool|None, white_balance_lock: bool|None,
                   width: int|None, height: int|None, fps: float|None, codec: str|None)
  ```
  - `lens` is a lens id from the report (`ultra_wide`, `wide`, `telephoto`), which means "zoom to that lens's `zoom_factor`".
  - `zoom` is in user units (0.5 = ultra-wide, 1 = wide), matching the report's `zoom.min`/`max`/`stops`.
  - **`zoom_duration_s` (Kamal, 2026-11-28: "zoom should come with a speed"):** how long the zoom or lens move takes, in seconds. `0` is an instant cut. It must be between 0 and 30, otherwise `UNSUPPORTED`.
  - Each lock: `true` locks at the current value, `false` returns to continuous auto, and `None` leaves it unchanged.
  - Only the fields given are changed. `lens` and `zoom` together is `UNSUPPORTED` ("give lens or zoom, not both").
  - It returns `{device, ok, applied}` or the AD-10 error.
- **Hub validation (core, pure), before anything is sent:**
  - an unknown or offline device is `DEVICE_OFFLINE`;
  - a lens not in `lenses`, a zoom outside `[min, max]`, a lock not in `locks`, or a format, fps or codec not in `formats` is `UNSUPPORTED` with `device` set;
  - width, height, fps or codec while that device is recording (an open clip) is `INVALID_STATE`, and nothing is sent.
- **Wire (AD-5):** `camera.configure` gains optional fields `zoom`, `zoom_duration_s`, `locks {focus?, exposure?, white_balance?}`. The format fields become optional as a group: all four or none. The node replies `reply {ok, applied:{…}}`, where `applied` holds the values actually in effect (e.g. the clamped zoom).
  - New node→hub event `settings.changed {changes:{…}, source: "local"|"hub", age_ms?}`, sent when the zoom is changed on the phone itself (debounced to the final value, about 0.5 s).
  - Update `protocol/README.md` and the schemas.
- **iOS:**
  - **Zoom:** if `zoom_duration_s` > 0, apply it via `ramp(toVideoZoomFactor:withRate:)` with rate = |log2(target/current)| / zoom_duration_s (AVFoundation's rate is in powers of two per second), so the move takes about that long. If it is 0 (or the rate is not finite), set `videoZoomFactor` directly. A new command cancels an ongoing ramp (`cancelVideoZoomRamp`). User units are converted with the first switch-over factor, as the UI already does. A lens change is the same as a zoom change, so the recording never stops.
  - **Locks:** `.locked` / `.continuousAuto` for focus and exposure, `.locked` / `.continuousAutoWhiteBalance` for white balance. Each is checked with `is…ModeSupported`; if unsupported, reply `UNSUPPORTED`.
  - **Format:** goes through the existing `configure` path, with its rollback. While recording it's refused with `INVALID_STATE` (defence in depth).
  - **Screen:** the status area shows the lock state (small "AF-L / AE-L / AWB-L" badges).
- **Hub state:** the hub tracks each device's current settings (format, zoom, locks) from configure replies and `settings.changed`. `get_status` and `list_devices` show them, so the monitor page (Story 1.8) can read them.
- **Manifest:** a `settings_changes` list of `{node_id, label, hub_ns, wall, source, changes}`. Each entry is also logged as event `settings.changed`.

**Never:**
- No snapshots (Story 1.6) and no manual focus distance, ISO or shutter values. Locks only.
- A lens change never swaps the capture input (that would stop the file).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Lens mid-record | recording, `lens:"telephoto", zoom_duration_s:3` | zoom ramps to 4× over about 3 s, clip continues; settings.changed in manifest | N/A |
| Zoom | `zoom: 2.5` | applied 2.5 (or clamped value reported in `applied`) | N/A |
| Out of range | `zoom: 100` / `lens:"macro"` | `UNSUPPORTED`, device named; nothing sent | N/A |
| Format while recording | recording, `width/height/fps` | `INVALID_STATE`; recording untouched; nothing sent | N/A |
| Format idle | not recording, 1920×1080@60 HEVC (in report) | applied; status and manifest updated | node refusal → passed through |
| Lock | `focus_lock:true` | locked; `applied.locks.focus=true` | unsupported on device → `UNSUPPORTED` |
| Local zoom | user taps 2× on the phone | `settings.changed` source `local` in manifest | N/A |
| Partial format | only `fps` given | `UNSUPPORTED` "give width, height, fps and codec together" | N/A |

</frozen-after-approval>

## Code Map

- `hub/spielberg/core/session.py`: the session model, the per-device command path (`_command`, gather, Lock), and where the manifest model lives. Put the validation in a new pure `core/camera_settings.py`, and keep the device settings state on the device/registry side.
- `hub/spielberg/core/registry.py`: devices with a `capabilities` dict (the stored report body) and `recording_state`.
- `hub/spielberg/adapters/mcp/server.py`: the tools (`_run`, `_tool_error`). Add `configure_camera` there.
- `protocol/messages/camera.configure.schema.json`, `reply.schema.json`, and the part.* schemas (`age_ms` pattern). `protocol/manifest.schema.json`.
- `ios/Sources/Spielberg/CameraController.swift`:
  - `configure(width:height:fps:codec:)` around line 349, with its rollback;
  - `rampToZoomStop` around 511 and `setZoom` around 525;
  - `capabilitiesReport` around 314 (it gives the lens zoom factors).
- `HubClient.swift`: command dispatch and `sendNodeEvent` (queue + `age_ms`). `CameraView.swift`: the status area.
- `hub/tools/fake_node.py`: extend it for the new fields.
- Run tests with `env -u PYTHONPATH uv run pytest -q`. Build with `xtool dev build`. Do not touch the running hub or install the app.

## Tasks & Acceptance

**Execution:**
- [x] `protocol/` -- the camera.configure extension, reply `applied`, the settings.changed schema, the manifest `settings_changes`, and the README.
- [x] `hub/spielberg/core/camera_settings.py` + session/registry wiring -- validation, device settings state, settings_changes.
- [x] `hub/spielberg/adapters/mcp/server.py` -- the `configure_camera` tool; `get_status`/`list_devices` show current settings.
- [x] `hub/tools/fake_node.py`, `hub/tests/` -- unit tests for every matrix row's validation, plus an integration test (lens mid-record → settings_changes, format while recording → INVALID_STATE).
- [x] `ios/Sources/Spielberg/{CameraController,HubClient,CameraView}.swift` -- zoom, lens, locks, format via the command; local zoom → settings.changed; lock badges.
- [x] `hub/tools/camera_demo.py` -- a CLI: start a shot, then telephoto → wide → zoom 2.5 → lock focus → try 1080p (expect INVALID_STATE) → stop; print the results and settings_changes.
- [x] `hub/README.md`, `ios/README.md`.

**Acceptance Criteria:**
- Given the iPhone recording via the hub, when `camera_demo.py` runs, then each lens and zoom change applies without stopping the clip (one file), the 1080p request returns INVALID_STATE, and the manifest lists the settings changes.

## Implementation Notes

- Auto-approved (Kamal's standing instruction). Agent decisions:
  - Lens = zoom to the lens factor.
  - Locks are booleans.
  - Zoom is in user units. `zoom_duration_s` (default 1 s; 0 = instant) sets the speed, per Kamal.
  - Format fields all-or-none.
  - Local zoom taps are reported as settings.changed.

- **On-device verification (2026-11-28, session 20261128-110450):**
  - Telephoto over 3 s → 4, wide → 1, zoom 2.5 instant, focus lock on and off: all applied.
  - 1080p while recording: INVALID_STATE.
  - One continuous clip, `lens-demo_iphone17_01.mov`, with all six settings_changes in the manifest.
- **Review:** pass 1 led to 15 patch groups. 84 hub tests pass and the iOS build is clean.

## Spec Change Log

## Review Triage Log

Pass 1 (BH = blind hunter, ECH = edge-case hunter, VG = verification gap):

| Finding | Verdict | Route |
|---|---|---|
| Stale settings after an app relaunch (BH, ECH) | medium | Patch |
| configure holds the session lock across the node command (BH) | medium | Patch |
| iOS format applied, then zoom/lock fails: error and a changed camera (BH, ECH x2, VG) | medium | Patch (rollback) |
| Format change may reset zoom; applied echoes fps (BH x2) | medium | Patch (read back) |
| Node can claim source "hub" (BH) | low | Patch (schema) |
| Partial-format applied KeyError (ECH) | low | Patch |
| Timeout then a late apply leaves stale state (ECH) | low | Patch (zoom unknown) |
| Pre-session local change lands in the session (ECH) | low | Patch |
| fps tolerance sends the caller value (BH) | low | Patch |
| zoom_duration_s validated without zoom; confusing lens message (ECH, BH) | low | Patch |
| Initial format not in settings_changes (ECH claim) | low | Patch |
| Manifest lacks zoom_duration_s (BH) | low | Patch |
| demo leaves the session open on failure (BH) | low | Patch |
| iOS non-finite zoom (ECH) | low | Patch |
| applied/create_session/orphan tests; age_ms for settings (VG x3, VG other) | medium | Patch (tests) |
| Unvalidated `applied` into the manifest (BH) | false | ws.py validates inbound reply frames against reply.schema (shared settings defs) |
| Swift bodies not schema-checked (VG) | low | Deferred (already logged for 1.3) |
| Local-report generation race (ECH) | low | Rejected (debounce plus cancel covers the practical case) |
| demo remote-hub use; README wrap (BH) | low | Rejected |

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- all pass.
- `. ~/.local/share/swiftly/env.sh; cd ios && xtool dev build` -- clean.

**Manual checks:**
- With the phone connected, run `uv run python tools/camera_demo.py`; one continuous clip, with the expected results.
