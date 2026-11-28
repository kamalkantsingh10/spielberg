---
title: 'Story 1.2: Hub daemon accepts nodes over the shared protocol'
type: 'feature'
created: '2026-11-28'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '984a57438120f8607c92f9dabd02fcc30a1496b8'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/documents/planning-artifacts/architecture/architecture-spielberg-2026-11-28/ARCHITECTURE-SPINE.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Every phone feature needs one hub to connect to and one message contract to speak. Neither exists yet.

**Approach:** Create `protocol/` with the first JSON Schemas, and a Python 3.12 uv project `hub/` that has a pure core and adapters. A single asyncio process advertises `_spielberg._tcp` over mDNS, accepts nodes on WebSocket `/node` (LAN port), and serves MCP over Streamable HTTP on `127.0.0.1` with `list_devices` and `get_events`. A fake-node script stands in for a phone.

## Boundaries & Constraints

**Always:**
- **Protocol:**
  - Messages are JSON text frames with the envelope `{v, type, id}`, where `v` is the string `"MAJOR.MINOR"` and the hub supports major `1`.
  - The first frame must be `hello {v, type:"hello", id, node_id (UUIDv4), label, app_version, recording_state}`.
  - The second frame is `capabilities.report`, with `lenses`, `zoom` (min and max), `formats` (width, height, fps list, codecs), `locks`, `audio_inputs`, `device_clock`, `timestamp_source` and `model`.
  - The hub replies `hello.ack` to a valid hello. Errors use the AD-10 shape, `{code, message, device?}`, inside an `error` message with the same `id`.
  - The schemas live in `protocol/messages/*.schema.json` and `protocol/errors.json`. The hub validates every inbound frame against them, with no hand-copied shapes.
- **Hexagonal core (AD-1):** `hub/spielberg/core/` imports only the stdlib and `core/ports.py`, with no I/O, asyncio servers or third-party imports. A unit test enforces this by scanning the imports.
- **Device registry:** the core holds the registry, keyed by `node_id`. A device appears in `list_devices` only after a valid hello and a valid capability report. It is marked disconnected, not deleted, when the socket closes.
- **Event log (AD-11):** the core keeps an ordered event log with an increasing `seq` and hub monotonic ns timestamps. It records `node.connected`, `node.rejected` (with the reason), `node.disconnected` and `capabilities.received`. `get_events(since_seq)` returns the events after that seq.
- **State machine:** the core implements the full AD-1 session state machine as a pure transition table (`idle → armed → recording ⇄ paused → ended → collecting → done`). An illegal transition raises `INVALID_STATE`. It is unit-tested even though no MCP tool drives it yet.
- **Config:** settings come from `~/.config/spielberg/hub.toml`, created with defaults if it's missing: `node_port = 8765`, `mcp_port = 8766`, `default_session_dir = "~/Videos/spielberg"`. The MCP listener binds `127.0.0.1` only.
- **Logs:** structured JSON lines on stdout, which journald collects.

**Never:**
- No sessions, recording, markers, snapshots, uploads, keypad or screen work (later stories).
- No GStreamer or PyGObject dependency yet.
- The agent must never enable, start or install the systemd unit, or change ufw. Kamal does that, following `hub/README.md`.
- No authentication (trusted LAN, per the spine).

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Happy path | Valid hello, then valid capabilities.report | `hello.ack`; the device is listed with its node_id, label and capabilities; events connected and capabilities.received | N/A |
| Bad major | hello with `v:"2.0"` | `error {code:UNSUPPORTED}`, then the socket closes; no device entry | event `node.rejected` |
| Invalid frame | Non-JSON, schema-invalid, or a first frame that isn't hello | `error {code:UNSUPPORTED}` naming the problem, then the socket closes; no device entry | event `node.rejected` |
| Reconnect | Same node_id connects again | The entry is updated in place (label and capabilities), not duplicated | N/A |
| Disconnect | Socket closes | Device stays listed as `connected:false` | event `node.disconnected` |

</frozen-after-approval>

## Code Map

The project is greenfield beyond `ios/` (Story 1.1, unrelated). Versions that resolve today are mcp 2.3.0, zeroconf 0.154.0, starlette 1.10.0, uvicorn 0.54.0 (`uvicorn[standard]` for WebSockets) and jsonschema 4.26.0. Python 3.12.3 and uv 0.11.9 are installed, and avahi-daemon is running. zeroconf (pure Python) is used for mDNS; the spine leaves the library choice open. Both listeners run as two uvicorn servers in one asyncio loop.

## Tasks & Acceptance

**Execution:**
- [x] `protocol/messages/{envelope,hello,hello.ack,capabilities.report,error}.schema.json`, `protocol/errors.json`, `protocol/http.md` (stub listing the AD-4 routes as "to be defined"), `protocol/README.md` -- the wire contract.
- [x] `hub/pyproject.toml` -- uv project `spielberg-hub`, Python 3.12, script entry point `spielberg-hub`; dev dependency pytest.
- [x] `hub/spielberg/core/{ports.py,registry.py,events.py,session_state.py,errors.py}` -- the pure core: the `Clock` port, the device registry, the event log, the transition table, and the error codes from `protocol/errors.json` (loaded by an adapter and passed in, or mirrored and checked by a test).
- [x] `hub/spielberg/adapters/protocol_schemas.py` -- loads and validates frames against `protocol/`.
- [x] `hub/spielberg/adapters/nodes/ws.py` -- the Starlette WebSocket `/node`: handshake, validation, feeding the core.
- [x] `hub/spielberg/adapters/mcp/server.py` -- MCP Streamable HTTP with stateless `list_devices` and `get_events(since_seq)`.
- [x] `hub/spielberg/adapters/discovery.py` -- zeroconf advertisement of `_spielberg._tcp` on `node_port` with TXT `v=1`.
- [x] `hub/spielberg/{config.py,app.py,__main__.py}` -- hub.toml loading, the composition root, and both servers in one loop with clean shutdown.
- [x] `hub/systemd/spielberg-hub.service` -- a user unit, `After=graphical-session.target`, running `uv run spielberg-hub` from the repo.
- [x] `hub/tools/fake_node.py` -- a test client that sends a valid hello and capabilities (iPhone 17 Pro-like stops 0.5/1/2/4/8×), with flags for a bad major and a bad frame.
- [x] `hub/tests/` -- core tests (state machine, registry and reconnect, events since_seq, the no-I/O import check) plus one integration test that starts the app on free ports and drives the I/O matrix rows with a WebSocket client and an MCP client.
- [x] `hub/README.md` -- run it in the foreground, install the user unit, open the ufw port, and use the fake node.

**Acceptance Criteria:**
- Given the hub running (`uv run spielberg-hub`), when `avahi-browse -rt _spielberg._tcp` runs, then the service is listed with the node port.
- Given the fake node has connected, when an MCP client calls `list_devices`, then the device is returned with its node_id, label and capabilities.
- Given the hub running, when the MCP port is probed on the LAN IP, then the connection is refused (it is bound to 127.0.0.1 only).

## Implementation Notes

- Spec auto-approved under Kamal's standing instruction (2026-11-28: no approval checkpoints). Decisions made by the agent: ports 8765 (nodes) and 8766 (MCP); zeroconf for mDNS; `v` as a "MAJOR.MINOR" string; the state machine is built now but not wired to tools.

## Spec Change Log

## Review Triage Log

Pass 1 patches applied; full suite green after fixes.

Pass 1 (BH = blind hunter, ECH = edge-case hunter, VG = verification gap):

| Finding | Verdict | Evidence / route |
|---|---|---|
| Superseded socket re-registers and steals the entry; wrong `superseded` flag (BH, ECH x3, VG) | medium | `_register` sets conn_token unconditionally. Patch. |
| CAPABILITY_FIELDS hand-copies the schema (BH) | medium | 1.3 adds fields, which would be silently dropped. Patch. |
| ws.py reply send outside try; send or close raises on a gone peer (BH, ECH x2) | medium | Handler crash on the reject path. Patch. |
| uvicorn SystemExit bypasses the listener-failed path (VG, ECH) | low | Verified with a busy port: exit 3, no log. Direct fix. Patch, plus test. |
| No post-hello invalid-frame integration test; `last_seq` never asserted (VG x2) | medium | Pre-verified gap. Patch. |
| Undeclared ifaddr/referencing deps (BH) | low | Direct correction. Patch. |
| Unit `uv run` re-syncs at start (BH) | low | Direct correction (`--frozen`). Patch. |
| Minor-version rule undocumented; error id null vs README (BH x2) | low | Doc correction. Patch. |
| No handshake timeout or liveness (BH, ECH) | medium | Real. Heartbeat and `DEVICE_OFFLINE` are AD-13 work in Epic 4. Deferred. |
| get_events cursor breaks on hub restart (BH, ECH) | medium | Hub restart recovery is AD-13 (Epic 4). Deferred. |
| mDNS addresses captured once, possibly before Wi-Fi is up; VPN interfaces (BH, ECH) | medium | Real under systemd at login. Check in 1.3 with the phone. Deferred. |
| ARMED cannot be cancelled; COLLECTING has no failure edge (BH) | medium | Real. Belongs to session tools in Story 1.4 and 1.7. Deferred. |
| hello `recording_state` lacks if/then for reconnect fields (BH) | low | AD-13 reconcile is Epic 4. Rejected for now. |
| mDNS advertises the configured port when it is 0 (BH, ECH) | low | Port 0 is never used outside tests (advertise=False). Rejected. |
| Event log unbounded (ECH) | low | A few events per connect; negligible. Rejected. |
| Label or node_id trailing newline passes `$` (ECH) | low | Phones generate these values. Rejected. |
| Config errors are tracebacks; unknown keys ignored; config tests (BH, ECH, VG) | low | Keep it light. Rejected. |
| No automated mDNS test (VG) | low | The manual avahi check is in the spec. Rejected. |
| `_raise_first` vs best_match; envelope-missing KeyError; startup hang deadline; binary close code; fake_node crash on close; README `--once` and path (BH, ECH) | low | Cosmetic or unlikely. Rejected. |
| No auth or trust model (BH) | false | The spine's Deferred section states a trusted home LAN. |
| Planning edits missing from the diff (BH) | false | The diff was scoped to code on purpose. |

## Verification

**Commands:**
- `cd hub && uv run pytest -q` -- expected: all tests pass, including the I/O matrix integration test.
- `cd hub && uv run spielberg-hub` & `uv run python tools/fake_node.py` -- expected: `hello.ack`; then `avahi-browse -rt _spielberg._tcp` shows the service.
