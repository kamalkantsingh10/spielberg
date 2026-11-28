---
title: 'Stories 2.2 + 2.3: the keypad runs the shoot, and a key records the screen'
type: 'feature'
created: '2026-11-28'
status: 'in-review'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '00ede354bf2251ef5142de2e00643d11ddb53bcf'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/documents/planning-artifacts/architecture/architecture-spielberg-2026-11-28/ARCHITECTURE-SPINE.md'
  - '{project-root}/hub/README.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The keypad reader and the screen recorder work on their own (Epic 2 groundwork), but they don't drive sessions. Kamal can't run a shoot from the pad, and the screen isn't recorded with the cameras.

**Approach:**
- Wire the keypad into the session core with Kamal's mapping.
- Wire the screen recorder in as a keypad-only pseudo-device whose clips live in the same session folder, manifest and `clips.csv`.
- The keypad always wins over the agent.

## Boundaries & Constraints

**Always:**
- **Mapping (Kamal, 2026-11-28; `[keypad.actions]` in hub.toml decides key2 and key3):**
  - **`primary` (key 1):**
    - In `idle` (no open session): create a session in `default_session_dir`, make every connected camera live, and start recording with clip name `shoot`.
    - In `armed`: start the armed live set, or every connected camera if the agent set none (name `shoot`).
    - In `recording`: **pause**.
    - In `paused`: **resume**.
  - **`end` (knob double-press):** end the session from `armed`, `recording` or `paused` (same path as the agent's `end_session`, including auto-collect). In other states it is logged only.
  - **`key2` = `"screen"`:** toggle `screen_on`. Only the flag changes outside `recording`; it applies at the next start or resume.
  - **`key3` = `"marker"`:** `add_marker("keypad")` while `recording` or `paused`; otherwise logged only.
  - **`knob_press`, `knob_left`, `knob_right`, and `"none"` actions:** logged only.
- **Pause (AD-2):**
  - **Pausing:** stop every live device's clip and the screen, then set `user_hold`. The state becomes `paused` and the live set from before the pause is remembered.
  - **While `user_hold` is set:** any agent `start_recording` returns `USER_PAUSED`. The agent's `stop_recording`, `add_marker`, `configure_camera`, `get_snapshot` and `end_session` still work.
  - **Resuming:** clear `user_hold` and open a new segment. Restart the remembered live set with each device's last clip name (NN increments), and restart the screen if `screen_on`.
- **Screen pseudo-device (AD-2, AD-8 as amended):**
  - It has label `screen`. It is shown in `get_status` (with `screen_on` and recording state) and in the monitor's `/api/monitor` as a tile without a preview: REC, clip name, timer, fps and codec from `[screen]`.
  - Its clips are named `screen_<NN>.mp4` (NN counts per session), written directly into the session folder. Use the recorder's `basename` plus `part_max_s` splitting. Every splitmux part is a part of that clip (`screen_03.mp4`, then `screen_03_p2.mp4`… or the recorder's pattern, adjusted so names stay unique and AD-8-like).
  - **Manifest:** parts get `start_hub_ns`/`end_hub_ns` from the recorder (it is on CLOCK_MONOTONIC, so hub time). They are `collected: true` at once (already in the folder) with their size; computing the sha256 is optional here (skip it, to keep the loop free). `clips.csv` rows have camera `screen`.
  - It never needs a collect.request. It runs only while the session is `recording` and `screen_on`.
  - **No MCP tool and no wire message can start or stop it.** The agent can only see it.
- **Events (AD-11):** every press is its own event type: `keypad.primary`, `keypad.end`, `keypad.key2`, `keypad.key3`, `keypad.knob_press`, `keypad.knob_left`, `keypad.knob_right` (with `count`). Each carries the action taken or "ignored: <reason>". Keypad `connected`/`disconnected` events, `session.paused`/`session.resumed`, and `screen.on`/`screen.off`/`screen.started`/`screen.stopped` (with filename) are logged too.
- **Composition (`app.py`):**
  - The keypad adapter starts with the hub. If the pad is absent or permission is denied, the hub still runs (log it, show it in get_status/monitor as keypad disconnected).
  - The screen recorder needs PyGObject. The main checkout's uv venv must use `--system-site-packages` (as `hub/README.md` describes); recreate it and keep `env -u PYTHONPATH`. If `gi` can't be imported, the hub runs without screen recording and reports `screen: unavailable`.
- **Keypad vs agent precedence:** keypad actions take the same session lock as the agent's tools, so they serialize; the keypad never waits for an agent call longer than the command timeout.

**Never:**
- No MCP tool or wire message for screen recording.
- No changes to the phone app (the agent-visible behaviour is unchanged apart from USER_PAUSED).
- No sudo.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Keypad start | idle, 1 phone connected | session created, phone records `shoot_iphone17_01.mov`, events logged | no cameras → session still starts (empty live set), logged |
| Pause | recording, screen_on | phone and screen clips end; `paused`; user_hold | N/A |
| Agent vs hold | paused, agent `start_recording` | `USER_PAUSED` | N/A |
| Resume | paused | new segment; `shoot_iphone17_02.mov`, `screen_02.mp4` | N/A |
| Screen toggle idle | armed, key2 | `screen_on` true, nothing recorded yet; screen starts at start | N/A |
| Screen toggle recording | recording, key2 twice | screen clip starts, then ends; manifest + clips.csv rows | recorder failure → event, `screen_on` stays, status shows error |
| End | knob double-press while paused | `ended → collecting → done` (phone clips collected; screen already in) | N/A |
| Marker | key3 while recording | marker `keypad` with hub_ns | idle → logged only |
| Pad missing | no pad | hub runs; status keypad disconnected | N/A |
| Agent screen | any MCP attempt | no such tool exists | N/A |

</frozen-after-approval>

## Code Map

- `hub/spielberg/core/session.py`: the session service. It has state, live set, segments, `_command`, the lock, end_session, the auto-collect path, and the transitions incl. PAUSE/RESUME (in `session_state.py`; PAUSE and RESUME already exist). Add `user_hold`, pause/resume, keypad action dispatch and the screen pseudo-device bookkeeping. Keep the core pure: the recorder and keypad are reached through `core/ports.py` `ScreenRecorder` / `Keypad`.
- `hub/spielberg/adapters/keypad/evdev_keypad.py`, `mapping.py`: emit `KeyPress(button, hub_ns, count)`. `hub/spielberg/adapters/screen/recorder.py`, `parts.py`: `start(output_dir, basename, part_max_s)`, part callbacks.
- `hub/spielberg/config.py`: `[keypad]`, `[keypad.actions]`, `[screen]` already exist.
- `hub/spielberg/app.py`: composition root and the servers (node, MCP, monitor from 1.8).
- `hub/spielberg/adapters/mcp/server.py`: tools. Only get_status changes, plus the USER_PAUSED error mapping.
- `protocol/manifest.schema.json`: allow the screen device entry and parts; add `user_hold` and pause history if needed.
- Tests: unit-test the keypad dispatch and pause/resume with fake Keypad/ScreenRecorder ports; an integration test with fake ports plus a fake node. The real recorder test stays opt-in via `SPIELBERG_SCREEN_TEST=1`.
- Run tests with `env -u PYTHONPATH uv run pytest -q`. Don't touch the running hub process; don't install the iOS app.

## Tasks & Acceptance

**Execution:**
- [ ] `hub/spielberg/core/` -- user_hold, pause/resume, keypad action dispatch, the screen pseudo-device, events.
- [ ] `hub/spielberg/app.py` -- wire the keypad and screen adapters; degrade gracefully.
- [ ] Recreate `hub/.venv` with system site packages (gi), verify `import gi` and the test suite.
- [ ] `protocol/manifest.schema.json` + README -- screen device and parts, pause.
- [ ] `hub/spielberg/adapters/monitor/` -- show the screen tile and the keypad connection in the header (if 1.8 has landed).
- [ ] `hub/tests/` -- every matrix row with fake ports.
- [ ] `hub/tools/keypad_session_demo.md` or a README section -- the manual test script for Kamal (press sequence and what to expect).

**Acceptance Criteria:**
- Given the hub running with the pad and the phone, when Kamal presses key1 (start), key2 (screen on), key1 (pause), key1 (resume), key3 (marker) and double-presses the knob (end), then the session folder ends `done` with `shoot_iphone17_01/02.mov`, `screen_01/02.mp4`, a marker, and every press in get_events.

## Implementation Notes

- Auto-approved (Kamal's standing instruction). Agent decisions:
  - The keypad session clip name is `shoot`.
  - Screen clips are named `screen_<NN>.mp4`.
  - Screen parts are marked collected without a sha256.
  - A marker from key3 has the text `keypad`.

## Spec Change Log

## Review Triage Log

Pass 1 patches applied; full suite green. Real screen test blocked by Mutter 'Session creation inhibited' (screen locked or a share active). Joint device check with Kamal pending.

Pass 1 (BH = blind hunter, ECH = edge-case hunter, VG = verification gap):

| Finding | Verdict | Route |
|---|---|---|
| Keypad does not always win: FIFO plus a 10 s drop (BH, ECH claim) | high | Patch (priority lock, never drop) |
| Pause drops not_stopped, then resume restarts a still-recording camera (BH, ECH) | medium | Patch |
| Resume drops offline cameras for good (BH, ECH) | medium | Patch (pending_restart on reconnect) |
| Auto-stop lost across pause/resume (ECH) | medium | Patch |
| Screen device and number used before a successful start (BH, ECH, VG) | low | Patch |
| screen_error persists after turning off (ECH) | low | Patch |
| Cancelled screen start leaves the run set (ECH) | medium | Patch |
| Shutdown lock handling, `_busy` None, double stop (BH, ECH) | medium | Patch (via `_Exclusive`) |
| Stop order differs; screen EOS delays cameras (BH) | low | Patch (gather) |
| Upload route accepts screen files (ECH) | low | Patch |
| fps hard-coded; keypad loop crash leaves a stale status; log level (BH) | low | Patch |
| Duplicate results in events; empty message beside the screen tile; docs keys (BH) | low | Patch |
| Shutdown-with-screen, app wiring, config actions, keypad priority tests (VG, BH) | medium | Patch (tests) |
| Real recorder only opt-in (VG) | medium | Deferred to a manual run (D-Bus needed); also run once now |
| Screen timer untested (VG) | low | Rejected |

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- all pass.
- `cd hub && env -u PYTHONPATH uv run python -c "import gi"` -- works in the hub venv.
