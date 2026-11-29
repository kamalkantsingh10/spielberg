---
title: 'Story 4.1: Health status and warnings before anything is lost'
type: 'feature'
created: '2026-11-29'
status: 'done'
baseline_commit: 'f5ad9dd29b14f1eb7a51a0eae5d3bf732bb781ad'
route: 'dispatch'
review_loop_iteration: 0
context: ['{project-root}/documents/implementation-artifacts/epic-4-context.md', '{project-root}/protocol/README.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The agent cannot see a camera's battery, free storage, heat, mic route or iOS signing expiry, nor the hub's own disk, so a 3–4 h shoot can die silently (full phone, expired app, flat battery).

**Approach:** Every node sends raw `health.report` values (new protocol message, v1.3); the hub core alone judges them against `hub.toml` thresholds and the session's remaining planned time, shows them in `get_status` and the monitor, and logs a warning event whenever a warning starts or clears.

## Boundaries & Constraints

**Always:** nodes report raw values only, never thresholds (AD-11). Core stays I/O-free: the hub app measures its own disk and hands the number to the core. Warning codes are the existing `STORAGE_LOW`, `BATTERY_LOW`, `SIGNING_EXPIRING`. A warning is logged once when it starts and once when it clears, never every check. Fleet: iPhones (ios/) and the hub-local cameras `webcam`, `ipcam` (2026-11-29; Android dropped).

**Never:** automatic actions (no auto-stop, no thermal throttling: heat is report-only, Kamal pauses from the keypad). No warnings without an open session (values still shown). No clock-sync fields.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Storage short | iPhone 4K30 HEVC, free 20 GB, 2 h left | `health.warning STORAGE_LOW` for that device | — |
| Storage fine again | same device, files deleted, free 200 GB | `health.cleared STORAGE_LOW` | — |
| Battery | 15 %, not charging | `BATTERY_LOW`; at 15 % charging → cleared | — |
| Signing | expires in 1 h, 3 h left | `SIGNING_EXPIRING` | expiry unknown → no warning |
| Hub disk | free < all cameras' estimated bytes for the remaining time (local cams counted twice: staging + session copy) | `STORAGE_LOW` with device `hub` | disk not measurable → logged, no warning |
| Mic route | `audio_route` changes between reports | `health.audio_route` event {from, to} | first report: no event |
| Heat | `thermal_state` becomes serious/critical | `health.thermal` event; no warning code | — |
| No session | any values | shown in `get_status`, no warning events | — |
| Bad report | schema-invalid `health.report` | `error UNSUPPORTED`, socket closed (existing rule) | — |

</frozen-after-approval>

## Code Map

- `protocol/messages/health.report.schema.json` -- NEW. Fields (all nullable except envelope): `battery_pct` 0–100, `charging` bool, `free_bytes` int, `thermal_state` enum nominal|fair|serious|critical, `audio_route` string, `signing_expires_at` ISO-8601 string. Schemas load from disk (`adapters/protocol_schemas.py`), so the file alone makes the type valid.
- `protocol/README.md` -- add the message and bump to v1.3 (hub stamps `PROTOCOL_VERSION`; find it in `core/registry.py`).
- `hub/spielberg/core/registry.py` -- `NODE_EVENT_TYPES` (line ~30): add `health.report`; `Device`: add `health` dict + `health_hub_ns`.
- `hub/spielberg/core/session.py` -- `on_node_event` (~1407) dispatches by type: route `health.report` to the new evaluator; `status()` (~1341): add per-device `health` (values, age_s, active warning codes) and top-level `hub_disk`. Call the evaluator in `create_session` (~396) and on recording start.
- `hub/spielberg/core/health.py` -- NEW, pure: `evaluate(...) -> set of (code, device)` plus estimated bytes/s per device = width×height×fps×`bits_per_pixel` (default 0.2: iPhone 4K30 ≈ 50 Mbit/s, matches 0.4 GB/min). Remaining = planned_duration_s − elapsed since create (≥ 0).
- `hub/spielberg/core/events.py` -- add `HEALTH_WARNING`, `HEALTH_CLEARED`, `HEALTH_AUDIO_ROUTE`, `HEALTH_THERMAL`.
- `hub/spielberg/config.py` -- `[health]`: `battery_low_pct` (20), `bits_per_pixel` (0.2), `storage_margin` (1.1), `check_interval_s` (60). Follow `_screen`/`_keypad` parsing style.
- `hub/spielberg/app.py` -- periodic task (like `run_preview_leases`): every `check_interval_s` measure `shutil.disk_usage` of the active session folder (else `default_session_dir`), pass to core, re-evaluate.
- `hub/spielberg/adapters/local_cams/node.py` -- send `health.report` after handshake and every 30 s: `free_bytes` of `DATA_DIR`, others null.
- `ios/Sources/Spielberg/HubClient.swift` + NEW `Health.swift` -- after handshake, every 30 s and on battery/thermal/route change: `UIDevice` battery (monitoring on), `volumeAvailableCapacityForImportantUsage`, `ProcessInfo.thermalState`, `AVAudioSession.currentRoute` input port name, expiry from `embedded.mobileprovision` `ExpirationDate` (plist inside the CMS blob) else null.
- `hub/spielberg/adapters/monitor/static/app.js` -- tile line: battery %, ⚡ if charging, free GB, heat if serious/critical; warning badge.
- Reuse, don't change: event log (`events.py` append), `get_events`, schema validation path, `tools/fake_node.py` (add a `--health` option for tests).

## Tasks & Acceptance

**Execution:**
- [x] `protocol/messages/health.report.schema.json`, `protocol/README.md` -- schema + docs, v1.3 -- protocol first (AD-5)
- [x] `hub/spielberg/core/health.py`, `events.py`, `registry.py`, `session.py`, `config.py` -- store, evaluate, status, events -- core judges
- [x] `hub/tests/test_health.py` -- unit-test every matrix row on the pure evaluator + one fake-node integration (report → status → events) -- I/O matrix
- [x] `hub/spielberg/app.py` -- disk task -- hub disk warning
- [x] `hub/spielberg/adapters/local_cams/node.py` -- report -- local cams
- [x] `ios/Sources/Spielberg/Health.swift`, `HubClient.swift` -- report -- iPhones
- [x] `hub/spielberg/adapters/monitor/static/app.js` -- show health -- Kamal's view
- [x] `hub/README.md`, `ios/README.md` -- document

**Acceptance Criteria:**
- Given webcam, ipcam and an iPhone connected, when the agent calls `get_status`, then each device shows its latest health values and age, and `hub_disk` shows free bytes.
- Given a session with `planned_duration_s`, when a threshold is crossed at create, at start, on a report or on the periodic check, then exactly one `health.warning` event is appended, and one `health.cleared` when it no longer holds.
- Given a real hub with both local cameras, when checked over 100 periodic evaluations (fast interval), then no duplicate or flapping events and no crash.

## Design Notes

Warning identity is `(code, device_label)`; the core keeps the active set per session and diffs it after each evaluation, so events are edge-triggered. Hub-disk need = Σ over session cameras of est. bytes/s × remaining × margin, plus local cameras' own estimate again (their staging copy). Signing expiry comes from the node as an absolute time; the core compares with `WallClock.local_now()`.

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q -k "not real_keypad"` -- expected: all pass
- `cd ios && xtool dev build` -- expected: builds clean
- `uv run python tools/list_devices.py` with the hub running -- expected: webcam/ipcam health present

## Implementation Notes

- Checkpoint 1 auto-approved per Kamal's standing instruction (no approval checkpoints, 2026-11-28).
- Decided without asking (not user-visible choices): bits_per_pixel 0.2 estimate; 30 s report period; edge-triggered events; thermal and mic route as plain events (no new error codes).
- Spec ~1900 tokens (over the 1600 guideline); kept whole because protocol, core and node senders ship together. Auto-approved.

## Review Triage Log

| # | Finding (layer) | Verdict | Evidence | Route |
|---|---|---|---|---|
| 1 | Omitted field = None: false audio_route change, warnings clear then re-fire (blind, VG, edge x2) | medium | `report_values` replaces every field; test pins DJI Mic -> None | patch: absent key keeps last value; route event only when both sides known |
| 2 | Offline session cameras judged on stale values, warnings hang (blind, VG, edge) | medium | `_health_cameras` uses every session device's last values; disconnect doesn't re-check | patch: judge connected cameras only, re-check on disconnect (4.2 adds offline handling) |
| 3 | Past planned time need = 0, so 0 bytes free never warns (edge) | medium | `remaining_s` floors at 0 -> `camera_need_bytes` 0 | patch: need at least 60 s of recording |
| 4 | Transient disk measure failure clears then re-raises hub warning (edge) | low | `set_hub_disk(None)` -> evaluate skips hub -> cleared | patch: keep last good free_bytes, record error |
| 5 | Local cams report the hub disk, so a low disk gives 3 STORAGE_LOW (blind) | low | node.py sends disk_usage of DATA_DIR | patch: skip per-camera storage for local cameras |
| 6 | free_bytes as JSON float skipped (edge) | low | `isinstance(free, int)`; schema integer admits 2.0e10 | patch: accept int or float, not bool |
| 7 | Format change re-check not tested (VG) | gap | grep: no test | patch: add test |
| 8 | Which disk the hub measures not tested (VG) | gap | only free_bytes > 0 asserted | patch: assert hub_disk.path before/after create; `_disk_free` on missing path |
| 9 | Docs: protocol README "iOS sends 1.0" stale; event payload comments; amber tile wording; epic-4-context says 5.4 standing (blind) | low | read the files | patch: correct the text |
| 10 | Local-cam health loop untested (blind, VG) | gap | no test imports LocalCameraNode | defer: real-hub acceptance run showed free_bytes from both local cams |
| 11 | Monitor JSON disk_warnings/warnings not asserted (VG, blind) | gap | grep | defer (display only) |
| 12 | iOS Health.swift not run on a device (blind) | maybe-false | compiled only | defer: on-phone check at end of Epic 4 |
| 13 | Create uses a disk reading up to 60 s old / wrong disk for a custom folder (blind, edge) | low | app measures on its loop | defer |
| 14 | Mic route change is not a warning code (blind, edge) | false | spec I/O matrix: route is a `health.audio_route` event in the log (frozen intent) | reject |
| 15 | No signing warning before a session (blind) | false | frozen: "No warnings without an open session" | reject |
| 16 | Event cursors lost on restart (blind) | false | epic context assigns it to 4.3 | reject |
| 17 | No hysteresis near threshold (edge) | low | possible flap over hours | reject: fix adds complexity, rare |
| 18 | Two devices sharing a label collide (edge) | low | hub warns node.label_conflict | reject |
| 19 | Disk result raced by session change (edge) | low | sub-second window | reject |
| 20 | Unknown format -> estimate 0 (edge) | false | `default_format(capabilities)` fallback; schema requires >= 1 format | reject |
| 21 | Non-camera devices judged (blind) | false | every registry device is a camera node | reject |
| 22 | Double count assumes one disk (blind) | low | documented "counted twice" | reject |
| 23 | charging null counts as not charging (blind) | false | deliberate conservative choice | reject |
