---
title: 'Story 1.6: The agent checks framing with a snapshot'
type: 'feature'
created: '2026-11-28'
status: 'in-review'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '51da49ac45e9f606f13a656d83ffe6c5cadff7f8'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/protocol/README.md'
  - '{project-root}/protocol/http.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The agent can zoom and reframe (Story 1.5) but can't see the result. Composition is blind.

**Approach:**
- `get_snapshot(device)` asks the phone for one low-res JPEG of the current camera view.
- The phone uploads it over HTTP `PUT /snapshots/{request_id}`.
- The tool returns it to the agent as an MCP image.
- It works idle or recording, without disturbing the recording.
- The same frame path will later feed Kamal's monitor page (Story 1.8), so it must be cheap.

## Boundaries & Constraints

**Always:**
- **Wire (AD-4/AD-5):**
  - Hub→node `snapshot.request {request_id (UUIDv4), max_width (default 640, 160–1920), quality (0.3–0.95, default 0.7)}`.
  - The node immediately replies `reply {ok}`, or `error` if it can't capture. It then does `PUT http://<hub>:<node_port>/snapshots/{request_id}` with `Content-Type: image/jpeg`.
  - `protocol/http.md` defines the route: the body is at most 2 MB; the response is 204, 404 for an unknown or expired request_id, 413 if too large, 415 if not image/jpeg.
  - Only request_ids the hub issued are accepted, and only once; they expire after the snapshot timeout.
- **Hub:**
  - `get_snapshot(device: str, max_width: int = 640)` sends the request and waits for the upload (timeout `snapshot_timeout_s`, default 5, in hub.toml).
  - It returns MCP content: the JPEG as an image (`image/jpeg`) plus text JSON `{device, width, height, bytes, hub_ns, zoom, settings}`.
  - Unknown or offline device: `DEVICE_OFFLINE`. Timeout: `DEVICE_OFFLINE` "snapshot timed out".
  - Snapshots are kept in memory only (latest per device), not written to disk. Event `snapshot.taken` (no image data).
  - Validate the JPEG magic bytes (FF D8 FF).
- **iOS:**
  - Capture from a frame source that can run alongside `AVCaptureMovieFileOutput` without stopping or glitching the recording.
  - Prefer an `AVCaptureVideoDataOutput` (BGRA or 420f, `alwaysDiscardsLateVideoFrames = true`) whose delegate stores only the latest buffer cheaply, and converts and encodes it only when a snapshot is requested.
  - If the session can't add a video data output next to the movie output on this device (`canAddOutput` false), fall back to `AVCapturePhotoOutput` with the lowest-cost settings. Log which path is active and expose it in the capabilities report as `snapshot_source` (optional field).
  - The JPEG matches the recording's orientation and zoom (what the clip sees). It's scaled to `max_width`, preserving the aspect ratio.
  - The upload uses `URLSession` to the same host and port the WebSocket uses.

**Never:**
- No continuous preview stream (that's Story 1.8). This builds only the single-shot path, but keeps the latest-frame buffer reusable.
- No snapshots saved into the session folder, and no full-resolution stills.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Idle snapshot | connected, idle | image returned within about 1 s, ≤ 640 px wide | N/A |
| While recording | recording a clip | image returned; clip continues as one file with no gap | N/A |
| Offline | unknown or disconnected label | `DEVICE_OFFLINE` | N/A |
| Timeout | node never uploads | `DEVICE_OFFLINE` "snapshot timed out" after the timeout | the late upload gets 404 |
| Bad upload | unknown request_id, a second PUT, non-JPEG, > 2 MB | 404 / 404 / 415 / 413 | logged |
| Concurrent | two `get_snapshot` calls for the same device | both get an image (separate request_ids) | N/A |

</frozen-after-approval>

## Code Map

- `hub/spielberg/adapters/nodes/ws.py`: the Starlette app on node_port serving `/node`. Add the `PUT /snapshots/{request_id}` route to the same app. `NodeEndpoint.command` is the request/reply path.
- `hub/spielberg/core/session.py`: the session service pattern (lock, `_command`, `DEVICE_OFFLINE`). Snapshots don't need the session lock; put them in a small `core/snapshots.py` (pure: request bookkeeping and expiry) and wire it in app.py.
- `hub/spielberg/adapters/mcp/server.py`: tools. The MCP SDK version is mcp 2.3.0. Return image content via the SDK's Image or ImageContent type; check the installed SDK for the exact API.
- `hub/tools/fake_node.py`: add `snapshot.request` handling that PUTs a tiny valid JPEG (generate one in-process, e.g. a fixed minimal JPEG byte string).
- `ios/Sources/Spielberg/CameraController.swift`: the session config (`configureAndStart`), the outputs, and `isSessionReady`. `HubClient.swift`: command dispatch and the resolved hub host and port.
- Run tests with `env -u PYTHONPATH uv run pytest -q`. Build iOS with `xtool dev build` (don't install, and don't touch the running hub).

## Tasks & Acceptance

**Execution:**
- [x] `protocol/messages/snapshot.request.schema.json`, an optional `snapshot_source` in the capabilities report, `protocol/http.md` (the route), and the README.
- [x] `hub/spielberg/core/snapshots.py` + `adapters/nodes/ws.py` route + `adapters/mcp/server.py` `get_snapshot` + config `snapshot_timeout_s`.
- [x] `hub/tools/fake_node.py` + `hub/tests/` -- unit tests for request bookkeeping (expiry, single use) and an integration test for every matrix row.
- [x] `ios/Sources/Spielberg/{CameraController,HubClient}.swift` (+ a new `Snapshotter.swift` if cleaner) -- the latest-frame buffer, JPEG encode, upload.
- [x] `hub/tools/snapshot_demo.py` -- saves `get_snapshot` output to a file, idle and then during a 10 s recording, and reports clip continuity.
- [x] `hub/README.md`, `ios/README.md`.

**Acceptance Criteria:**
- Given the iPhone connected, when `snapshot_demo.py` runs, then JPEGs are saved for idle and mid-recording, and the recording is one continuous clip.

## Implementation Notes

- Auto-approved (Kamal's standing instruction). Agent decisions:
  - Upload on the node port.
  - Snapshots kept in memory only.
  - VideoDataOutput first, PhotoOutput as the fallback.
  - 640 px by default.

## Spec Change Log

## Review Triage Log

Pass 1 patches applied; full suite green. Device check batched with 1.7 and 1.8 (Kamal).

Pass 1 (BH = blind hunter, ECH = edge-case hunter, VG = verification gap):

| Finding | Verdict | Route |
|---|---|---|
| Photo fallback reconfigures a live output (BH, ECH) | medium | Patch |
| Photo delegate leak/hang (BH, ECH) | medium | Patch |
| Stale held buffer, no freshness check (BH, ECH) | medium | Patch |
| Full-rate 4K video data output cost (BH) | medium | Patch (throttle to 4 fps in the delegate) |
| Disconnect while waiting gives the full timeout (BH, ECH) | medium | Patch |
| INVALID_STATE undocumented; refusal untested (BH, ECH, VG) | medium | Patch |
| No snapshot.failed event (BH) | low | Patch |
| `latest` unused (BH) | low | Patch (shown in get_status) |
| zoom is the commanded value (BH) | low | Patch (doc) |
| quality not exposed (BH) | low | Patch |
| Content-Type checked late; 413 without drain (BH, ECH) | low | Patch |
| Race in the integration test (BH, ECH) | low | Patch |
| fake_node URLError/IPv6 (ECH) | low | Patch |
| source data race; stale lastError; SOF 0 (BH, ECH) | low | Patch |
| timeout config not asserted (VG) | low | Patch |
| Upload not tied to the requesting peer (BH) | low | Rejected: trusted LAN (spine Deferred); the request_id is single-use and expires |
| Upload-before-reply ordering untested (BH) | low | Rejected (the future is registered before send by construction) |
| iOS orientation/scale untested (VG) | low | Deferred (no Swift test target; manual checklist) |

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- all pass.
- `. ~/.local/share/swiftly/env.sh; cd ios && xtool dev build` -- clean.
