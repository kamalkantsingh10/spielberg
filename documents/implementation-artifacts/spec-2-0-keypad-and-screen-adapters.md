---
title: 'Epic 2 groundwork: keypad reader and screen recorder adapters (2.1 + 2.3 adapter halves)'
type: 'feature'
created: '2026-11-28'
status: 'in-progress'
route: 'dispatch'
review_loop_iteration: 0
context:
  - '{project-root}/documents/planning-artifacts/architecture/architecture-spielberg-2026-11-28/ARCHITECTURE-SPINE.md'
  - '{project-root}/documents/specs/spec-spielberg/stack.md'
  - '{project-root}/documents/planning-artifacts/research/technical-spielberg-feasibility-risks-2026-11-27/imports/local-probes-2026-11-27.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Epic 2 needs two pieces of Linux hardware I/O: an exclusive keypad reader and a dialog-free screen recorder. Both are risky first-build checks, and both are independent of the session logic that Epic 1 is still changing.

**Approach:** Build both as standalone hub adapters behind core ports, each with a CLI to exercise it by hand. **Don't wire them into the session core.** Story 2.2/2.3 integration does that after Epic 1 lands. This runs in parallel with Epic 1 (Kamal, 2026-11-28).

## Boundaries & Constraints

**Always:**
- **Ports:** in `hub/spielberg/core/ports.py`, add only the `Keypad` and `ScreenRecorder` protocols. Don't touch `session.py`, `registry.py`, `app.py`, `adapters/mcp`, `adapters/nodes` or `protocol/` (Epic 1 is editing them in parallel).
  - `Keypad`: async iterator / callback of `KeyPress(button: "start"|"pause"|"end"|"screen", hub_ns)` plus `connected`/`disconnected` notifications.
  - `ScreenRecorder`: `start(output_dir, basename, part_max_s) -> ScreenPart info`, `stop()`, part callbacks `(filename, base_time_ns, start_hub_ns, end_hub_ns)`.
- **Keypad adapter** (`hub/spielberg/adapters/keypad/`), using python-evdev 2.0.x:
  - Find the pad by VID/PID `1189:8890` (configurable in hub.toml `[keypad] vid/pid`). It exposes several event nodes (keyboard, consumer, mouse); grab **every** event node of that device, so no keystroke from it leaks into the focused app.
  - Map key codes to the four buttons via hub.toml `[keypad.map]`. The default assumes the pad is programmed to send **F13 → start, F14 → pause, F15 → end, F16 → screen**: unused keys, harmless if a grab ever fails.
  - Hot-replug: watch for the device disappearing and reappearing (poll `evdev.list_devices()` every 1 s, or pyudev if trivially available), re-grab, and report connected/disconnected.
  - Ignore key-up and autorepeat (value 2); only key-down counts.
  - Runs as a normal user. If permission is denied, report a clear error naming the udev rule.
- **Keypad config and setup:**
  - `hub/spielberg/adapters/keypad/ch57x-config.yaml` for `ch57x-keyboard-tool`, mapping the pad's first four keys to F13–F16. Find the pad's key layout from the tool's docs.
  - `hub/udev/70-spielberg-keypad.rules`: `SUBSYSTEM=="input", ATTRS{idVendor}=="1189", ATTRS{idProduct}=="8890", TAG+="uaccess"`, plus a hidraw rule so `ch57x-keyboard-tool` can program it without root.
  - `hub/setup/install-udev.sh` prints and installs the rule with sudo. **The agent never runs sudo**; it's for Kamal.
- **Screen adapter** (`hub/spielberg/adapters/screen/`), using system PyGObject + GStreamer 1.24 (verified present: `pipewiresrc`, `vah264enc`, `vah265enc`, `splitmuxsink`, `pulsesrc`):
  - Use the **direct Mutter ScreenCast D-Bus API**: `org.gnome.Mutter.ScreenCast.CreateSession` → `Session.RecordMonitor("", {"cursor-mode": 1})` → `Start` → `PipeWireStreamAdded(node_id)`. This was proven dialog-free on this machine (local probe P2).
  - Pipeline: `pipewiresrc path=<node>` → `videorate` (constant 30 fps) → `videoconvert`/VA upload → `vah264enc` (or `vah265enc` if configured) → `h264parse` → `splitmuxsink` (mp4 or matroska; `max-size-time` from `part_max_s`, default 600 s), plus an audio branch from the default PulseAudio/PipeWire source (`pulsesrc` → `audioconvert` → `avenc_aac` or `opusenc` → into the muxer) on the same pipeline clock.
  - Part naming: a `basename` passed in by the caller, producing `<basename>_<NN>.mp4` via `splitmuxsink`'s location pattern (`%02d`, starting at 01). Report each part's GStreamer base time and running time as monotonic ns.
  - **Python venv:** the hub's uv venv must see the system `gi` (PyGObject). Use `uv venv --system-site-packages` or the documented spine approach, and record exactly what was done in `hub/README.md`. **Keep `env -u PYTHONPATH`**: the ROS paths must not leak in. If system site-packages make the existing tests fail, isolate the screen adapter's import so the rest of the hub doesn't need `gi`.
- **CLIs:**
  - `hub/tools/keypad_probe.py` lists matching devices, grabs them, prints each press as JSON, and handles replug.
  - `hub/tools/screen_probe.py --seconds 20 --out /tmp/x` records the primary monitor, prints the parts, and then runs `ffprobe` on them (fps, duration, gaps between parts).
- **Tests:** unit tests for the pure pieces (key mapping, repeat filtering, replug state, part-name and timing bookkeeping). The real devices are exercised by the CLIs only; their tests are marked or skipped when hardware or `gi` is missing.

**Never:**
- No sudo, no installing udev rules, no flashing the keypad. Prepare the files and instructions for Kamal.
- No MCP tool for screen recording (AD-2: keypad only).
- No edits to the Epic 1 files listed above.

</frozen-after-approval>

## Code Map

- `hub/spielberg/core/ports.py`: existing `Clock`, `NodeLink`, `Storage`, `Scheduler` protocols. Only add to it.
- `hub/pyproject.toml`: add `evdev==2.0.*`. Mind the system-site-packages question for `gi`.
- `hub/spielberg/config.py`: hub.toml loading. Add optional `[keypad]` and `[screen]` sections with defaults, without breaking existing keys or tests (it's shared with Epic 1, so keep the edit minimal and additive).
- Local facts: the keypad is present as `HID 1189:8890` on event8 (kbd), event24 (Keyboard) and event25 (mouse). The user is **not** in the `input` group, so reading needs the udev rule. The session is Wayland on GNOME 46 with GStreamer 1.24.2.
- Run tests with `env -u PYTHONPATH uv run pytest -q`.

## Tasks & Acceptance

**Execution:**
- [ ] `hub/spielberg/core/ports.py` -- the Keypad and ScreenRecorder protocols.
- [ ] `hub/spielberg/adapters/keypad/` -- the evdev adapter, mapping, hot-replug, and the ch57x config yaml.
- [ ] `hub/udev/70-spielberg-keypad.rules`, `hub/setup/install-udev.sh`.
- [ ] `hub/spielberg/adapters/screen/` -- the Mutter + GStreamer recorder with splitmux parts and audio.
- [ ] `hub/tools/keypad_probe.py`, `hub/tools/screen_probe.py`.
- [ ] `hub/tests/test_keypad_mapping.py`, `hub/tests/test_screen_parts.py`.
- [ ] `hub/README.md` -- the keypad setup (program the pad, install the udev rule), the screen recorder, and the venv/`gi` note.

**Acceptance Criteria:**
- Given the udev rule installed and the pad programmed, when `keypad_probe.py` runs and Kamal presses each button, then four distinct button events print and nothing types into the focused window. Unplug and replug: re-grabbed.
- When `screen_probe.py --seconds 20` runs, then mp4 part(s) exist with a video track at a constant 30 fps plus an audio track, with no dialog shown. This can run headless from the agent's shell only if the session D-Bus is reachable; otherwise document it as Kamal's manual check.

## Implementation Notes

- Auto-approved (Kamal's standing instruction).
- Runs in a separate git worktree, in parallel with Epic 1 Stories 1.6–1.8. Merge it after those land.

## Spec Change Log

## Review Triage Log

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- all pass (hardware tests skipped).
- `cd hub && env -u PYTHONPATH uv run python tools/screen_probe.py --seconds 10 --out <scratch>` -- parts are produced (if the D-Bus session is reachable from the agent shell).
