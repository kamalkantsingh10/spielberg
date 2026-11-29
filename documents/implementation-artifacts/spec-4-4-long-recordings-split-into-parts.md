---
title: 'Story 4.4: Long recordings split into parts safely'
type: 'feature'
created: '2026-11-29'
status: 'done'
baseline_commit: 'a59f9c7bb2c8327de0c539c81e423492c78d6660'
route: 'dispatch'
review_loop_iteration: 0
context: ['{project-root}/documents/implementation-artifacts/epic-4-context.md', '{project-root}/protocol/README.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** The hub-recorded cameras (`webcam`, `ipcam`) write crash-safe files whose index space covers 2 h; a longer take would break that guarantee. And when any camera splits a clip, the hub reads the first part's `part.ended` as "the camera stopped": it leaves the live set and loses its auto-stop.

**Approach:** Local cameras roll into the next part (`_p2`, `_p3` …) every `part_max_s` at a keyframe, without dropping a frame. Part events carry an optional `reason` (`file_cap`, `reconfigure`) so the hub treats a split as the same recording continuing. iPhones have no size cap (MOV), so they don't split.

## Boundaries & Constraints

**Always:** protocol first (v1.4, additive: optional `reason` on `part.started` / `part.ended`). No frame lost or duplicated across a split; each part is a complete, playable file starting at its own 0. The manifest lists the parts of a segment in order. A camera stays live, keeps its auto-stop and its timeline is one clip across splits.

**Never:** changes to the iOS app; re-encoding the IP camera stream; Android.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Long take | local camera records 3 × `part_max_s` + a bit | parts `<file>`, `_p2`, `_p3`, `_p4`; each part.ended/started has `reason: file_cap`; frames across parts sum to the take; each decodes | — |
| Split mid auto-stop | `duration_s` spans a split | camera stays live; stopped at the original deadline | — |
| Split during a drop | node's split events queued, arrive after reconnect | still one recording; live; auto-stop kept | — |
| Split never continues | `part.ended reason file_cap`, no `part.started` within 10 s | camera leaves the live set (event says the split didn't continue); auto-stop cancelled | — |
| Plain stop | `part.ended` without a reason (or `stop`) | as today: not live, auto-stop cancelled | — |
| Collection | 4 parts | all 4 requested, uploaded, sha256-verified; `done` | — |
| Config | `part_max_s` outside 60 s–6900 s (2 h reserved minus margin) | config error at start | — |

</frozen-after-approval>

## Code Map

- `protocol/messages/part.started.schema.json`, `part.ended.schema.json` -- today: v, type, id, session_id, segment_index, part, filename, bytes (ended), *_device_ns, age_ms. Add optional `reason` enum `file_cap` | `reconfigure` | `stop` | `interrupted`. `protocol/README.md`: v1.4, the split rule.
- `hub/spielberg/core/session.py` -- part event handler (~1977-2040): `part.ended` with no other open part does `_cancel_auto_stop` + `_set_live(False, "part.ended")`; for `reason in (file_cap, reconfigure)` keep both and start a 10 s grace (scheduler) that drops the camera only if no next part arrives. The `part.started` "split" re-live branch (4.2, ~1997) stays for nodes without a reason. `_SPLIT_SUFFIX` already strips `_pN` for the clip stem.
- `hub/spielberg/adapters/local_cams/backends.py` -- `ClipWriter` (one appsrc → qtmux file, reserved index 2 h) and `Backend._feed` (keyframe gating). Add a split: once a clip has run `part_max_s`, at the next keyframe create the next `ClipWriter` (`<stem>_p<N>.mov`), switch feeding to it, and finish the old one off the streaming thread. Webcam frames are all keyframes; ipcam keyframes every 1 s.
- `hub/spielberg/adapters/local_cams/node.py` -- send `part.ended {reason: file_cap}` for the old part then `part.started {part: N, reason: file_cap}`; `_current` tracks the open part; uploads already handle any filename the hub knows.
- `hub/spielberg/config.py` -- `[[camera]] part_max_s` (default 3600), validated 60–6900.
- Reuse, don't change: collection (requests every part in the manifest), manifest segment → parts.

## Tasks & Acceptance

**Execution:**
- [x] `protocol/messages/part.*.schema.json`, `protocol/README.md` -- optional `reason`, v1.4 -- protocol first
- [x] `hub/spielberg/core/session.py` -- split keeps live + auto-stop; 10 s grace -- hub side
- [x] `hub/spielberg/config.py`, `adapters/local_cams/backends.py`, `node.py`, `app.py` -- part_max_s, keyframe split, events -- local cameras
- [x] `hub/tests/test_split.py` -- every matrix row (core with fake nodes; ClipWriter split with a GStreamer test source if available, else skipped) -- matrix
- [x] `hub/README.md` -- document

**Acceptance Criteria:**
- Given a real hub with `webcam` and `ipcam` at `part_max_s = 60`, when each records three 200 s takes (one with `duration_s`), then every take has 4 parts, frame counts across the parts match the take length at 30 fps within one keyframe, every part decodes, the timed take stops at its deadline, and all parts are collected and sha256-verified.

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q -k "not real_keypad"` -- expected: all pass

## Implementation Notes

- Checkpoint 1 auto-approved per Kamal's standing instruction (2026-11-28). Real run sized at three takes (Kamal: size runs by judgement).
- Decided without asking: default `part_max_s` 3600 (an hour, half the reserved index); 10 s grace for a split to continue.

## Review Triage Log

| # | Finding (layer) | Verdict | Evidence | Route |
|---|---|---|---|---|
| 0 | Webcam clips about 6 % short: C920 delivers ~28.3 fps, every frame written 33.3 ms apart, so 60 s plays as 56.3 s and drifts (real run; pre-existing in local cams) | high | ffprobe of take1_webcam_01_p2: 1689 frames, all gaps 0.0333 | patch: videorate to 30 fps CFR from source timestamps |
| 1 | Grace lapse cancels auto-stop for good; a late part.started (e.g. after a Wi-Fi drop) re-lives the camera without it, so a timed take never stops; lapse also acts while the camera is offline (blind, edge x3) | high | `lapse()` cancels auto-stop; split re-live branch doesn't re-arm | patch |
| 2 | Next-part path computed in the prepare thread without the lock: a stale prepare can delete a newer take's _p2 (blind) | medium | `_prepare` calls `part_path` unlocked | patch |
| 3 | Timeline stop line of a split clip shows only the last part's length/file (blind, edge) | medium | starts keyed per part filename | patch |
| 4 | Node `_split`: exceptions from old.finish()/stat() leave events unsent; call_soon_threadsafe on a closed loop; `_current` updated only after finish so hello reports a stale part (edge x3) | medium/low | read | patch |
| 5 | Split part.ended sets recording_state false during the gap (edge) | low | read | patch |
| 6 | Grace timer holds the old Device (blind) | low | captured at schedule | patch: look up by node_id |
| 7 | Protocol README claims pre-1.4 reasonless splits keep the recording (blind, edge) | medium | reasonless part.ended cancels auto-stop | patch: correct the doc (no node splits without a reason) |
| 8 | Tests: stop with a spare or preparing next part; prepare failure + retry spacing; stop/pause during the grace; restart/reconnect on part N > 1; GStreamer test timing-sensitive (VG, blind) | gap | mutations pass | patch |
| 9 | Split reasons duplicated in timeline.py; README concat command missing (blind) | low | read | patch |
| 10 | Next part keeps failing until past the 2 h reserved index; no agent warning (blind, edge) | medium | retry every 10 s, never forced | defer (needs repeated pipeline failure) |
| 11 | Configured part_max_s reaching the backend untested (VG) | gap | app.py assignment | defer |
| 12 | record.stop reply held by a finishing split up to ~10 s (blind) | low | finish is EOS on qtmux, normally sub-second | reject |
| 13 | H.265 parts not proven to decode alone (blind) | false | real run: every ipcam part decoded | reject |
| 14 | `reconfigure` reason unused (blind) | low | reserved for a future node | reject |
- Real run (before review fixes): webcam + ipcam, part_max_s 60, three 200 s takes: 4 parts each, timed take stopped at its deadline across splits, every part collected, sha256-verified and decodable; ipcam 5990-5997/6000 frames. It exposed webcam clips ~6 % short (jpegparse re-stamped frames at a fixed 33.3 ms, removing the C920's real gaps at ~28.3 fps).
- Fixed in review: webcam chain is now jpegdec ! videorate (30 fps CFR from real timestamps); a real 60 s take gives a 60.100 s file vs 60.104 s of hub time. After all fixes: 311 hub tests; 20-round stress_cams on webcam + ipcam: 0 failures, 40/40 clips at 30 fps with no gaps.
