---
title: 'Story 4.5: Uploads resume, and USB copies count'
type: 'feature'
created: '2026-11-29'
status: 'done'
baseline_commit: '7525cc79c624f72b764e0386ec280d257efc62a4'
route: 'dispatch'
review_loop_iteration: 0
context: ['{project-root}/documents/implementation-artifacts/epic-4-context.md', '{project-root}/protocol/http.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Collecting 40–50 GB per phone over Wi-Fi is slow. Kamal can copy a phone's clips into the session folder over USB, but the hub ignores such a file and uploads it again. And when the iPhone app goes to the background, its uploads pause silently: the agent is never told why collection stopped.

**Approach:** A clip file already sitting in the session folder (copied in by hand) counts as the upload's committed bytes: the phone sends only what is missing (nothing, for a full copy) plus its SHA-256, and the hub verifies as for any upload. The hub flags a collection that makes no progress for a while as stalled, naming the camera, so the agent can tell Kamal to bring the app to the front. Resumable uploads (HEAD + `Content-Range`, Story 1.7) are verified, not rebuilt.

## Boundaries & Constraints

**Always:** a clip counts as collected only after size and SHA-256 match the camera's own `file.complete` (AD-4). The hub never deletes a file Kamal copied in: a copy that fails verification is moved aside (`<file>.mismatch`), not deleted. No protocol message changes and no iOS change.

**Never:** the hub pulling files from a phone over USB itself; deleting anything on a camera.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Full USB copy | `<file>` copied into the folder, part not collected; `collect_files` | HEAD reports all bytes committed; camera sends `file.complete`; hub verifies; `file.collected` with `via: usb` | — |
| Partial copy | copy interrupted, `<file>` shorter than the clip | upload resumes from its size; verified at the end | — |
| Wrong copy | `<file>` with other content (same or other size) | verification fails: `<file>` moved to `<file>.mismatch`, event `file.verify_failed {kept: <file>.mismatch}`, upload restarts from 0 | — |
| Larger copy | `<file>` larger than the clip | moved aside to `.mismatch`, upload from 0 | — |
| Interrupted upload | Wi-Fi upload stops at 40 % | next attempt resumes from HEAD's committed bytes (existing; covered by a test) | — |
| Stalled | a connected camera has pending files and no committed-byte progress for `stall_after_s` (hub.toml, default 120 s) | one `collect.stalled {device, pending, since_s}` and a `get_status` flag; cleared (`collect.resumed`) when bytes move again | — |
| Done | every part collected | session `done` only then (existing) | — |

</frozen-after-approval>

## Code Map

- `hub/spielberg/adapters/storage/manifest.py` -- `FileStorage.committed_bytes` (~59), `append_chunk` (~68), `finish_file` (~107: verifies `.part` size + SHA-256, renames to `<file>`, on mismatch deletes the `.part`). Adopt: when HEAD/committed_bytes is asked for a not-yet-collected file and `<file>` exists without `.part`, rename `<file>` → `<file>.part` (atomic, same dir) and report its size; larger than the clip's known total → move to `.mismatch`, report 0. On a verify mismatch of an adopted file, move to `<file>.mismatch` instead of deleting (remember adopted names).
- `hub/spielberg/adapters/nodes/ws.py` or the HTTP routes module (HEAD/PUT `/sessions/{id}/files/{filename}`, `protocol/http.md`) -- pass the "adopted" fact through to the `file.collected` event (`via: usb`).
- `hub/spielberg/core/session.py` -- collection bookkeeping (`_on_file_event`, pending parts): stall tracking per camera from committed-byte progress (the app reports bytes via the routes; keep a last-progress hub_ns per node), checked on the existing health/periodic loop; events `collect.stalled` / `collect.resumed` in `core/events.py`; `get_status` collecting summary gains `stalled: [labels]`.
- `hub/spielberg/config.py` -- `stall_after_s` (120).
- Reuse, don't change: iOS uploader (HEAD then PUT chunks then `file.complete`), resumable upload routes, `collect_files`.

## Tasks & Acceptance

**Execution:**
- [x] `adapters/storage/manifest.py` + upload routes -- adopt copied files, move mismatches aside, `via: usb` -- USB copies
- [x] `core/session.py`, `core/events.py`, `config.py`, `app.py` -- stall detection and status -- tell the agent
- [x] `hub/tests/test_usb_adopt.py` -- every matrix row with the fake node's uploader -- matrix
- [x] `hub/README.md`, `protocol/http.md`, `documents/cameraman-agent-guide.md` -- document adoption (how to copy: into the session folder under the exact file name) and `collect.stalled`

**Acceptance Criteria:**
- Given a real hub, a finished session with local-camera clips, and those clips copied by hand into the session folder (one full, one truncated, one corrupted), when collection runs, then the full one is adopted without re-upload, the truncated one is completed by upload, the corrupted one is kept as `.mismatch` and re-uploaded, and the session reaches `done` with every sha256 verified.

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q -k "not real_keypad"` -- expected: all pass

## Implementation Notes

- Checkpoint 1 auto-approved per Kamal's standing instruction (2026-11-28).
- Decided without asking: adoption via the existing HEAD/committed-bytes path (no protocol change); stall flagged hub-side from upload progress instead of an iOS app-state message (no app change); 120 s stall threshold.

## Review Triage Log

| # | Finding (layer) | Verdict | Evidence | Route |
|---|---|---|---|---|
| 1 | A hand copy can still be deleted: `_adopted.discard` before the verdict, an exception resets `part.adopted`, crash between rename and save, `_verified` lost on restart moves a verified final aside (blind x2, edge x4, VG) | high | read `finish_file`, `_finish`, restore | patch: never unlink a mismatching file, always move aside; never touch a final the core has collected |
| 2 | A copy still being written is adopted at the HEAD (blind, edge) | medium | `adopt_copy` adopts any file present | patch: skip files modified in the last few seconds |
| 3 | `prepare_upload` mutates parts outside the session lock; an adoption OSError fails the HEAD (blind) | medium | read | patch |
| 4 | Stall: stale clock across collections, stalled kept after reconnect, permanently failed parts counted, SCREEN in `_upload_seen`; events lack session_id (blind, edge x3) | medium/low | read | patch |
| 5 | Timeline lacks file.adopted/collect.stalled/resumed; "kept as" printed twice (blind, VG) | low | `_problem` text + `kept` | patch |
| 6 | After a mismatched adopted copy the upload does not restart by itself; a manual collect_files finished it (real run 2026-11-29) | medium | session stayed collecting until collect_files | patch: re-request once automatically |
| 7 | Tests: adopted flag through a real restart; exception path keeps the copy; stall clock reset on reconnect; HEAD for a collected file after restart; one assertion that can't fail; restore `adopted` type check (VG, blind, edge) | gap | grep | patch |
| 8 | Docs: guide lacks file.adopted; collect_files failed reason and stalled key; stall checked only every check_interval_s; stale "older sessions not reloaded" README paragraph (blind, implementer) | low | read | patch |
| 9 | No way to accept a correct USB copy if the phone lost the clip or the app expired (blind) | medium | adoption needs the phone's sha | defer (new capability) |

- Real acceptance run (2026-11-29, webcam, auto_collect off): full copy adopted without upload (via usb), truncated copy completed by upload, both byte-identical to the camera's clip; a real corrupted copy (bytes flipped in the video data) failed verification and was kept as `.mismatch`; the session reached `done` after a manual collect_files (auto re-request added in review).
- After review fixes: 319 hub tests; real rerun (webcam, auto_collect off): full copy adopted (via usb), truncated copy completed, really corrupted copy kept as .mismatch then re-uploaded automatically; session done, all three byte-identical to the camera's clips.
