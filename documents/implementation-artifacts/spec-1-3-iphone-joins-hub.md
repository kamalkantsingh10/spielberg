---
title: 'Story 1.3: The iPhone joins the hub and reports what it really can do'
type: 'feature'
created: '2026-11-28'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '888cf06eca35a45745c23cf8650c5d1518206e50'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/protocol/README.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The hub (Story 1.2) can list devices, but the iPhone app (Story 1.1) doesn't connect to it yet, so the agent can't see the phone or what it can do.

**Approach:**
- The iOS app finds the hub over mDNS (`_spielberg._tcp`), opens the WebSocket `/node`, and sends `hello` with a persisted `node_id` and a label.
- It then sends a `capabilities.report` probed from the real camera, validated against `protocol/`.
- The app shows the hub connection state on screen.
- No hub code changes, apart from a small CLI to list devices.

## Boundaries & Constraints

**Always:**
- **Protocol:** frames must pass the existing `protocol/messages/*.schema.json` unchanged. `v` is `"1.0"`, ids are unique strings, and JSON is snake_case.
- **Discovery:** use `NWBrowser` for `_spielberg._tcp`, resolve to host and port, and connect with `URLSessionWebSocketTask` to `ws://<host>:<port>/node`.
  - On close or failure, reconnect with backoff (1, 2, 4… capped at 10 s).
  - Never stop the camera or a recording because the link drops (AD-13).
- **Identity:**
  - **`node_id`:** a lower-case UUIDv4 generated on first launch and stored in the **Keychain** (generic password, this app's service). It survives reinstall and re-sign.
  - **`label`:** defaults to `iphone17` and is stored in the Keychain too. It can be edited from the app with a small label control; the value must match `^[a-z0-9][a-z0-9_-]{0,31}$`, otherwise it is rejected with a message.
- **Capability report (AD-9):** probed from the active `AVCaptureDevice`, never hard-coded.
  - `model`: the `utsname` machine, e.g. `iPhone18,1`.
  - `lenses`: one per constituent device. `kind` comes from the device type (ultra-wide, wide or telephoto). `zoom_factor` is relative to the wide lens: the virtual device's switch-over factor for that lens ÷ the first switch-over factor, with the ultra-wide = min zoom ÷ first switch-over.
  - `zoom`: `{min, max, stops}` in the same user-facing units as the zoom buttons (`stops` = the Story 1.1 zoom stops).
  - `formats`: the distinct width×height of the device formats. `fps` is the standard rates (24, 25, 30, 60, 120, 240) that fall inside any range of that size. `codecs` is `hevc` and `h264`, plus `prores` only if `AVCaptureMovieFileOutput.availableVideoCodecTypes` contains a ProRes type while that format is active, or leave `prores` out.
  - `locks`: those whose `.locked` mode is supported (focus, exposure, white balance).
  - `audio_inputs`: from `AVAudioSession.availableInputs` (`uid`, `portName`).
  - `device_clock`: `host_time`.
  - `timestamp_source`: `capture_session_clock`.
- **Hello:** `recording_state` is `{recording: <is the movie output recording>}`.
- **On-screen hub state:** `searching` / `connected · <hub host>` / `reconnecting` / **`network permission denied`**. The last one is shown when `NWBrowser` reports a policy-denied DNS error (kDNSServiceErr_PolicyDenied, -65570). It must never fail silently.
- **Networking code:** kept out of `CameraController`, in its own `HubClient` file. Capabilities come from a function on the camera side that `HubClient` calls after the session is configured.

**Never:**
- No hub-to-phone commands yet (camera.configure, record.*). The app ignores unknown frames after `hello.ack`.
- No change to the Record button behaviour (it stays a test control until Story 1.4).
- The agent must not change ufw or install the systemd unit. Kamal does that.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Happy path | Hub running on the LAN, app launched | hello → hello.ack → capabilities.report; `list_devices` shows `iphone17` with real lenses and zoom stops | N/A |
| Hub down | No service found | Shows `searching`; connects when the hub appears | N/A |
| Link drop | Hub stops mid-session | Shows `reconnecting`; reconnects with backoff when the hub returns; camera unaffected | N/A |
| Permission denied | Local network permission off | Shows `network permission denied` | No retry storm; retry when the app returns to the foreground |
| Hub rejects | `error` frame received | Shows the error code and message in the status | Reconnect with backoff |
| Reinstall | `xtool dev` reinstall | Same `node_id` in hello | N/A |

</frozen-after-approval>

## Code Map

- `ios/Sources/Spielberg/CameraController.swift`:
  - Holds the virtual device (triple-first) and the zoom-stop computation (`zoomStops`, switch-over factor).
  - Add a read-only capability snapshot function here; don't restructure.
- `ios/Sources/Spielberg/CameraView.swift`: add the hub status line and the label control next to the existing format and status label.
- `ios/Info.plist`: `NSLocalNetworkUsageDescription` and `NSBonjourServices [_spielberg._tcp]` are already present (confirmed passing through in Story 1.1).
- `hub/` (Story 1.2): the WebSocket `/node` is on port 8765, and MCP is on `127.0.0.1:8766` (`/mcp`). `hub/tools/fake_node.py` shows a valid handshake. The hub stores the report body as is.
- Run tests with `env -u PYTHONPATH uv run pytest -q` (ROS is on PYTHONPATH).

## Tasks & Acceptance

**Execution:**
- [x] `ios/Sources/Spielberg/Identity.swift` -- Keychain-backed `node_id` and `label` (get-or-create).
- [x] `ios/Sources/Spielberg/Capabilities.swift` -- builds the `capabilities.report` body from the configured device (AD-9 rules above).
- [x] `ios/Sources/Spielberg/HubClient.swift` -- `ObservableObject`: NWBrowser discovery, WebSocket, handshake, reconnect with backoff, published status, permission-denied detection.
- [x] `ios/Sources/Spielberg/CameraController.swift` + `CameraView.swift` + `SpielbergApp.swift` -- wire HubClient after camera setup; show the hub status line and the label control.
- [x] `hub/tools/list_devices.py` -- a small MCP client that prints `list_devices` and the latest `get_events` as JSON (dev aid).
- [x] `hub/tests/test_capabilities_fixture.py` + `protocol/examples/iphone17pro.capabilities.json` -- an example report in the shape the iOS code produces, validated against the schema.
- [x] `ios/README.md` -- the hub connection section and the label edit.

**Acceptance Criteria:**
- Given the hub running (`uv run spielberg-hub`) and the phone on the same Wi-Fi, when the app launches and local-network permission is allowed, then `hub/tools/list_devices.py` shows `iphone17` with `model: iPhone18,1`, three rear lenses (ultra_wide, wide, telephoto) and stops including 0.5, 1, 2, 4 and 8.
- Given the app reinstalled with `xtool dev`, when it reconnects, then `node_id` is unchanged.

## Implementation Notes

- Auto-approved under Kamal's standing instruction (no approval checkpoints). Decisions made by the agent:
  - `node_id` and `label` are kept in the Keychain, so they survive reinstall.
  - The `NWBrowser` + `URLSessionWebSocketTask` pair is used.
  - `formats.fps` comes from standard rates intersected with the format ranges.
  - Permission denied is detected via -65570.

- **On-device verification (2026-11-28):**
  - The iPhone 17 Pro found the hub via mDNS and connected; ufw didn't block the LAN.
  - `list_devices` showed iphone17 / iPhone18,1 with lenses 0.5/1/4 (ultra_wide, wide, telephoto), zoom 0.5–64.56 with stops [0.5,1,2,4,8], 4K at 24/25/30/60, all three locks, and the built-in mic.
  - After deleting and reinstalling the app, node_id 6a350a5e-… was unchanged and the hub still listed a single entry.
  - The real report replaced the hand-written fixture.
- **Review patches:** 9 applied. The hub suite (28 tests) passes, and the iOS build is clean.

## Spec Change Log

## Review Triage Log

Pass 1 (BH = blind hunter, ECH = edge-case hunter, VG = verification gap):

| Finding | Verdict | Route |
|---|---|---|
| No hello.ack deadline, so the link hangs half-open (ECH) | medium | Patch |
| Backoff reset and "connected" before the hub accepts the report (ECH x2) | medium | Patch |
| Permission denial in resolve() still retries every 10 s (BH) | medium | Patch (spec violation) |
| Always resolves services.first (BH, ECH) | medium | Patch |
| Keychain read/write failure silently changes node_id (BH, ECH) | medium | Patch (reinstall AC) |
| Hub link gated on camera; shows "searching" forever (BH, ECH) | low | Patch (status text) |
| permissionDenied overwritten by setLabel; stale lastError; stale "connected" on foreground (ECH, BH) | low | Patch |
| Label: trailing newline passes ICU `$`; no lowercasing (VG, BH) | low | Patch |
| Comments and docs overstate (codecs probed, label in file names, ports, example "schema-tested") (BH, ECH, VG) | low | Patch (docs) |
| Swift-produced report never checked against the schema (VG, BH) | medium | Deferred. Mitigation: the fixture is replaced by the real on-device report after the phone test. |
| HubClient handshake and backoff not unit-tested (VG) | low | Rejected: no iOS test harness on Linux (keep it light); manual checklist |
| Fatal hub errors retried forever (BH) | low | Rejected: a 10 s backoff is harmless |
| recording_state sent only at hello (BH) | false | Spec scope: status updates come with recording in 1.4 |
| Lens list assumes constituent order (BH) | low | Rejected; verified by the real report on the device |
| Formats may include photo sizes; formats could be empty (BH, ECH) | low | Rejected: the hub ignores unrequested sizes, and an empty list is unrealistic |
| weak camera nil (ECH) | low | Rejected: the camera lives as long as the app |
| list_devices.py error handling (BH, ECH) | low | Rejected: dev aid |

## Verification

**Commands:**
- `. ~/.local/share/swiftly/env.sh; cd ios && xtool dev build` -- expected: clean build.
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- expected: all pass, including the example-report schema test.

**Manual checks:**
- With the hub running in the foreground and the app installed (`xtool dev`), `uv run python tools/list_devices.py` shows the iPhone with real capabilities. This needs the firewall port 8765 open and local-network permission allowed on the phone.
