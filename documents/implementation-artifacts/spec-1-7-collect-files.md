---
title: 'Story 1.7: The session ends as one folder with clips and a manifest'
type: 'feature'
created: '2026-11-28'
status: 'draft'
route: 'dispatch'
review_loop_iteration: 0
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
  - '{project-root}/protocol/README.md'
  - '{project-root}/protocol/http.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** After a session the clips are still on the phone. The session folder only has `manifest.json` and `clips.csv`, so the editor can't start.

**Approach:**
- When a session ends, the hub collects every clip into the session folder.
- The phone uploads each file over a resumable HTTP PUT, then reports `file.complete` with the SHA-256.
- The hub verifies the size and hash, then marks the clip as collected.
- The session reaches `done` when everything is in.
- `collect_files` retries anything missing.
- The phone never deletes its copy.

## Boundaries & Constraints

**Always:**
- **HTTP contract (AD-4), defined in `protocol/http.md`:**
  - `HEAD /sessions/{session_id}/files/{filename}` returns 200 with header `X-Committed-Bytes: N` (0 if nothing yet), or 404 if the session or file isn't expected.
  - `PUT` of the same path with `Content-Range: bytes start-end/total` (chunks, e.g. 8 MiB) appends at `start` only if `start` == the committed bytes. Otherwise it returns 409 with `X-Committed-Bytes`. A successful chunk returns 204.
  - The hub writes to `<filename>.part` with fsync per chunk, and renames it to `<filename>` only after verification.
  - Only filenames the hub assigned for that session (manifest parts) are accepted. No path separators.
- **Wire:**
  - Hub→node `collect.request {session_id, files:[{filename, start_hub_ns?}]}`. The node replies `reply {ok}` and then uploads in the background.
  - Node→hub event `file.complete {session_id, filename, bytes, sha256}` after its last chunk.
  - Node→hub event `file.failed {session_id, filename, reason}` if the file is missing on the phone or the upload gives up.
- **Hub core:**
  - `ended → collecting` happens automatically (`auto_collect`, default true, in hub.toml). It sends a collect.request to each device for its uncollected parts.
  - On `file.complete` the adapter verifies the size and SHA-256 of the `.part` file and renames it. The core marks the part `collected: true, sha256, bytes, collected_wall` and logs `file.collected`. A mismatch logs `file.verify_failed`, deletes the `.part`, and leaves the part uncollected (a retry can start from 0).
  - When every part is collected: `collecting → done` (event and manifest).
  - **`collect_files(session_id: str | None = None)`:** re-sends collect.request for the uncollected parts of that session (default: the latest). It returns `{session_id, state, pending:[{device, filename}], collected:n}`.
  - **Sessions:** the hub keeps finished sessions (by session_id, in memory plus the manifest on disk), so a **new session can be created while an old one is still collecting**. Collection events route to their own session's manifest by session_id. This resolves the deferred "old session's part events" item.
  - A device offline at collect time stays pending. When it reconnects, the hub re-sends collect.request for its pending files in any collecting session.
  - `clips.csv` gains a `collected` column (yes/no).
- **iOS:**
  - The uploader runs on a background queue in the foreground app, never while that device is recording. A record.start pauses uploads after the current chunk, and they resume when recording stops.
  - It computes the SHA-256 streaming (CryptoKit) and resumes from HEAD's committed bytes.
  - It keeps the idle timer disabled while uploading (AD-13).
  - It never deletes files.
  - The status line shows `⬆ 2/3 files 45%`.
- **Session folder:** flat, holding `manifest.json`, `clips.csv` and the clip files (`.part` only while in flight).

**Never:**
- The phone never deletes, and the hub never deletes a fully verified file.
- No background-app uploads (iOS foreground only, AD-13).
- No USB adoption path in this story.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Happy path | end_session with 2 clips | both uploaded and verified; manifest `collected:true`; state `done`; folder flat | N/A |
| Hash mismatch | node reports a wrong sha256 | `file.verify_failed`; part uncollected; state stays `collecting` | `collect_files` retries from 0 |
| Resume | upload interrupted at 40% | HEAD returns the committed bytes; the upload continues from there | N/A |
| Wrong offset | PUT with start ≠ committed | 409 + `X-Committed-Bytes` | node re-HEADs |
| Unknown file | PUT or HEAD for a filename not in the manifest | 404 | logged |
| Offline device | device offline at end | stays pending; collected after it reconnects | N/A |
| New session meanwhile | create_session while the old one is collecting | allowed; old collection continues into the old folder | N/A |
| Recording during upload | record.start on a device that is uploading | upload pauses; resumes after stop | N/A |
| Missing on phone | file not found on the device | `file.failed` logged; stays pending | retry gives the same; reported in `collect_files` |

</frozen-after-approval>

## Code Map

- `hub/spielberg/core/session.py`: state (add ENDED→COLLECTING→DONE use; the transitions exist), part records, manifest model, `_command`, lock, and the active session. Refactor to keep a `sessions: dict[session_id, Session]`, with an `active` pointer.
- `hub/spielberg/adapters/storage/manifest.py`: atomic writes and folder creation. Add a part-file writer and verifier (`.part` append with fsync, sha256, rename) as a storage port method.
- `hub/spielberg/adapters/nodes/ws.py`: the Starlette app on node_port (`/node`, and `/snapshots` from 1.6). Add the HEAD and PUT routes.
- `hub/tools/fake_node.py`: needs fake clip files (random bytes per filename, created at record.start) and an uploader (chunks + `file.complete`; flags for a bad hash or a mid-upload stop).
- `ios/Sources/Spielberg/`: `CameraController` (recordings in `Documents/<session_id>/`), `HubClient` (commands, events and the queue with `age_ms`, the hub host and port). Add `Uploader.swift`.
- Run tests with `env -u PYTHONPATH uv run pytest -q`. Build iOS with `xtool dev build` (no install; don't touch the running hub).

## Tasks & Acceptance

**Execution:**
- [ ] `protocol/` -- `collect.request`, `file.complete`, `file.failed`, manifest part fields `collected/sha256/collected_wall`, `http.md` routes, README.
- [ ] `hub/spielberg/core/` -- multi-session map, collecting/done, part collection state, pending-on-reconnect, `collect_files`, clips.csv column.
- [ ] `hub/spielberg/adapters/` -- HEAD and PUT routes, the `.part` writer and verifier, MCP `collect_files`, config `auto_collect`.
- [ ] `hub/tools/fake_node.py` + `hub/tests/` -- every matrix row (unit and integration with real HTTP uploads).
- [ ] `ios/Sources/Spielberg/Uploader.swift` + wiring -- chunked resumable upload, sha256, pause while recording, status line.
- [ ] `hub/tools/session_demo.py` -- after end, wait for `done` (or a timeout) and print the folder listing plus `ffprobe` of each clip if available.
- [ ] `hub/README.md`, `ios/README.md`.

**Acceptance Criteria:**
- Given the iPhone connected, when `session_demo.py --name collect-test` runs, then the session folder ends `done` with the clip file present, its sha256 matching the manifest, and `ffprobe` showing HEVC 3840×2160.

## Implementation Notes

- Auto-approved (Kamal's standing instruction). Agent decisions:
  - Collection is chunked with HEAD-based resume.
  - Files go to `.part` and are renamed after verification.
  - A multi-session map allows a new session while an old one is collecting.
  - Uploads pause while that device records.

## Spec Change Log

## Review Triage Log

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q` -- all pass.
- `. ~/.local/share/swiftly/env.sh; cd ios && xtool dev build` -- clean.
