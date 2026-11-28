---
title: "Story 1.8: Kamal's monitor page shows every camera live"
type: 'feature'
created: '2026-11-28'
status: 'in-review'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: 'fa7ab075a767a149bdbee88fe11f181c12321132'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/protocol/README.md'
  - '{project-root}/protocol/http.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Kamal can't see what the cameras see or what they're doing without walking to each phone. The agent's snapshot (1.6) is for the agent, not for him.

**Approach:** The hub serves a local monitor web page. Each connected camera gets a tile with a live low-res preview (about 480 px at about 2 fps), its recording status (clip name and timer), its settings and its health. A header shows the session state and the latest markers. Preview frames reuse the 1.6 latest-frame path and flow only while the page is open.

## Boundaries & Constraints

**Always:**
- **Listener:** a third listener on `127.0.0.1:<monitor_port>` (hub.toml, default 8767), local-only like MCP, in the same process and loop.
- **Page:** a single static page (HTML + vanilla JS + CSS, no build step, no CDN) shipped in the hub package.
  - It polls `GET /api/monitor` (JSON) every 500 ms.
  - Each tile shows `<img>` from `GET /frame/{label}.jpg?seq=N`, refreshed when the JSON says a newer frame seq exists.
  - It must look clean and readable at a glance on a desktop monitor: dark theme, grid of tiles, large REC indicator, monospace timers.
- **Tile content (per device in `list_devices`):**
  - label and model;
  - connected or offline (greyed out, with the last frame dimmed);
  - **● REC** with the clip `file`/`name` and a mm:ss timer from `start_hub_ns`, or idle;
  - format `3840×2160 · 30 fps · HEVC`; zoom `2.5×`; lock badges AF-L / AE-L / AWB-L;
  - upload progress if collecting (from 1.7);
  - health placeholders (battery, thermal, free storage) shown as "—" until Epic 4 reports them;
  - preview age, so a stale frame is visible (e.g. "frame 3 s old").
- **Header:** session_id, state (idle, armed, recording, ended, collecting, done), elapsed time, the last 5 markers, and the hub's own free disk space for the session folder.
- **Preview flow (protocol first):**
  - Hub→node `preview.start {max_width: 480, fps: 2, ttl_s: 10}`, renewed every few seconds while at least one monitor client has polled within the last 5 s. The node stops on its own when the ttl lapses, so a closed page or a dead hub stops previews without an explicit stop. An explicit `preview.stop` is also sent when the last client goes away.
  - The node pushes frames with `PUT /preview/{node_id}` (image/jpeg, ≤ 300 KB) on the node port. The hub keeps only the latest frame plus a seq per device, in memory.
  - Previews never disturb recording: they reuse the 1.6 latest-frame buffer, with JPEG encoding off the capture queue, and frames are dropped (not queued) if an upload is still in flight.
- **Health:** the monitor only reads hub state (`get_status`/registry/session); it never controls anything. No buttons that start, stop or configure.

**Never:**
- No LAN exposure (127.0.0.1 only for now; Kamal may ask for LAN later).
- No control actions from the page.
- No video streaming beyond the low-fps JPEG pushes, and no frames written to disk.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Page open, idle | one phone connected | tile with a live preview at about 2 fps, "idle", settings | N/A |
| Recording | agent starts `soldering` | tile shows ● REC `soldering_iphone17_01` with a running timer | N/A |
| Page closed | no poll for more than 5 s | hub stops renewing; the node stops previews within the ttl | N/A |
| Phone offline | link drops | tile greyed, "offline", last frame dimmed with its age | N/A |
| No session | hub idle | header "no session"; tiles still live | N/A |
| Bad preview PUT | unknown node_id, non-JPEG, too large | 404 / 415 / 413 | logged |
| LAN access | request to monitor_port on the LAN IP | refused (bound to 127.0.0.1) | N/A |

</frozen-after-approval>

## Code Map

- `hub/spielberg/app.py`: composition root; runs the uvicorn servers (node port, MCP). Add the monitor server the same way (`_serve` wrapper; startup failure handling).
- `hub/spielberg/adapters/nodes/ws.py`: node-port Starlette app (`/node`, `/snapshots/...` from 1.6, `/sessions/...` from 1.7). Add `PUT /preview/{node_id}`.
- `hub/spielberg/core/session.py` `status()` and `registry.list()`: the data for `/api/monitor`. The 1.6 snapshot store holds the per-device latest frame; reuse or extend it into a `FrameStore` (latest JPEG, seq and hub_ns per device).
- New `hub/spielberg/adapters/monitor/` (server.py + static/index.html, app.js, style.css).
- iOS: the 1.6 latest-frame buffer and JPEG encoder (`Snapshotter` or CameraController) and HubClient command dispatch. Add a preview loop timer honouring ttl.
- `hub/tools/fake_node.py`: answer preview.start by pushing tiny JPEGs at the requested fps until the ttl lapses.
- Run tests with `env -u PYTHONPATH uv run pytest -q`. Build iOS with `xtool dev build` (no install; don't touch the running hub).

## Tasks & Acceptance

**Execution:**
- [x] `protocol/` -- `preview.start`, `preview.stop`, the `PUT /preview/{node_id}` route in http.md, README.
- [x] `hub/spielberg/core/` -- frame store, monitor-client liveness, preview lease decisions (pure).
- [x] `hub/spielberg/adapters/monitor/` + `app.py` + config `monitor_port` -- `/`, `/api/monitor`, `/frame/{label}.jpg`.
- [x] `hub/spielberg/adapters/nodes/ws.py` -- the preview PUT route; the lease renewal task sending preview.start/stop.
- [x] `ios/Sources/Spielberg/` -- the preview loop (ttl, fps, drop-if-busy), reusing the 1.6 frame path.
- [x] `hub/tools/fake_node.py` + `hub/tests/` -- every matrix row (lease start/renew/expire, PUT validation, /api/monitor content, 127.0.0.1 bind).
- [x] `hub/README.md`, `ios/README.md` -- how to open the monitor.

**Acceptance Criteria:**
- Given the hub running and the iPhone connected, when Kamal opens `http://127.0.0.1:8767`, then he sees the iPhone tile with a live preview, its settings, and REC with the clip name and timer while the agent records.

## Implementation Notes

- Auto-approved (Kamal's standing instruction). Agent decisions:
  - Local-only on port 8767.
  - Polling JSON every 500 ms plus JPEG `<img>` refresh, no WebSocket to the browser.
  - Preview lease with a ttl, so the phones stay cool when nobody watches.
  - Health shown as placeholders until Epic 4.

## Spec Change Log

## Review Triage Log

Pass 1 patches applied; full suite green. Device check batched with 1.6 and 1.7 (Kamal).

Pass 1 (BH = blind hunter, ECH = edge-case hunter, VG = verification gap):

| Finding | Verdict | Route |
|---|---|---|
| Frame by label; duplicate labels show the wrong frame (BH, ECH) | medium | Patch (by node_id) |
| Refused preview.start: leased flag, 3 s retry storm, no reason shown (BH, ECH) | medium | Patch (back-off + reason) |
| Lease loop crash silent; finally re-raises (BH, ECH) | medium | Patch |
| Supersede doesn't reset the lease (ECH) | low | Patch |
| PUT /preview without a lease or from any peer (BH) | low | Patch (lease + peer check, cheap) |
| Stale page looks live; image error never retried (BH, ECH) | medium | Patch |
| bytes None overflow (ECH) | low | Patch |
| Protocol minor not bumped (BH) | low | Patch (1.1) |
| Docstring and README inaccuracies; alt text; iOS arg codes (BH) | low | Patch |
| Tests poke private fields (BH) | low | Patch |
| Port-clash, elapsed-freeze, refusal, Host, PUT-guard tests (VG, BH) | medium | Patch (tests) |
| Partly collected progress test (VG) | low | Deferred (display only) |
| Swift preview logic untested (VG) | low | Deferred (no Swift test target; checked on the device) |
| Streamed 413, preview.stop failure, multi-camera tests (BH) | low | Rejected (keep it light; multi-camera covered when the fleet arrives) |

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- all pass.
- `. ~/.local/share/swiftly/env.sh; cd ios && xtool dev build` -- clean.
