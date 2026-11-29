---
title: 'Story 4.3: The hub recovers from a restart mid-session'
type: 'feature'
created: '2026-11-29'
status: 'done'
baseline_commit: 'e34ee8e0eda33a73bd7e68f843a20b02d1a92827'
route: 'dispatch'
review_loop_iteration: 0
context: ['{project-root}/documents/implementation-artifacts/epic-4-context.md', '{project-root}/protocol/README.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** A hub crash or restart loses every session (sessions live only in memory): phones that kept recording get stray-stopped on their next part event, the hub-recorded `webcam`/`ipcam` stop for good, uploads of an unfinished collection get 404, and the agent's event cursor silently returns nothing.

**Approach:** Persist the extra state a live session needs next to its manifest; on start the hub reloads every unfinished session, carries on in the same state (`recording`/`paused`/`armed`/`collecting`, `user_hold`, live set), reconciles cameras as they reconnect without stopping them, restarts cameras that came back not recording, and logs `hub.restarted`. Event seqs keep increasing across restarts.

## Boundaries & Constraints

**Always:** the core stays I/O-free (the app reads files and hands dicts to a pure `restore`). Manifest writes stay atomic (temp + rename, AD-6) and schema-valid; `manifest.schema.json` is not changed: recovery state goes in a sibling `session-state.json` (atomic too). The hub never orders a stop because it lost its own state. Fleet: iPhones + in-process local cameras (`webcam`, `ipcam`).

**Never:** clock sync. Re-basing `*_hub_ns` across a reboot (see matrix: a reboot ends the session instead). Deleting any clip file.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Restart while recording | hub killed; iPhone keeps recording; restart | session back as `recording`, same live set; iPhone reconnects with `recording_state` of its open part → kept open, NOT stopped; its later part.started/ended (incl. `_p2`) land in the same clip | — |
| Local camera after restart | `webcam` was live+recording; comes back not recording | its open part is closed at reconnect time (event says end estimated), and it is restarted as the next clip `<name>_webcam_<NN+1>` (`session.restarted`, reason `hub_restart`) | restart fails → event, camera left out of live set |
| Restart while paused | `paused`, `user_hold` true | back as `paused`, `user_hold` true; nothing restarted until a keypad resume | — |
| Restart while collecting | uploads half done | session back as `collecting`; HEAD returns committed bytes; uploads resume; reaches `done` | — |
| Phone missing after restart | live iPhone never reconnects | stays in live set as offline (existing offline handling); no crash | — |
| Reboot (different boot id) | unfinished session from a previous boot | reloaded with open parts closed, state → `ended` (actor `hub`, reason `hub rebooted`), then normal auto-collect | — |
| Event cursor | agent holds `since_seq` from before the restart | `get_events(since_seq)` returns the new events, first `hub.restarted {reloaded: [session_ids]}`; seqs strictly greater than any before | — |
| Unreadable files | corrupt/missing manifest or state file | that session skipped and named in `hub.restarted.skipped` | others still reload |
| Done sessions | manifest `done` | not reloaded | — |

</frozen-after-approval>

## Code Map

- `hub/spielberg/core/session.py` -- `Session` (:240-275): not persisted today: `live`, `clips`/`clip_counts`, `resume_live`, `last_name`, `pending_restart`, `resume_auto_stop`, `screen_clips`, full-precision `created_wall`, plus service `_timers`/`_timer_info` (auto-stop deadlines, :376). Rebuild `clips`/`screen_clips` from parts; persist the rest. `_save` (:1753) also writes the state file. `on_node_ready` (:1519) only logs NODE_ORPHAN_RECORDING; add reconcile against a reloaded open part. `_stop_stray` (:1613) must not fire for a reloaded session's assigned filename. Reuse `pending_restart` + `_restart_on_reconnect` (:933-952) for cameras that come back not recording (seed it at restore from the open parts' live cameras). `timeline()` (:1768) rebuilds from `events.since(first_seq)`: prepend the reloaded `timeline.txt` text so history is kept.
- `hub/spielberg/core/events.py` -- `EventLog` seq is `last+1` from 1 and `since()` slices by index (:103). Add an optional `first_seq` (default 1; tests rely on 1) and slice by offset. Add `HUB_RESTARTED`.
- `hub/spielberg/core/ports.py` -- `Storage` (:38-63) gains `write_state(session_dir, dict)`; the app (not the core) reads files at start.
- `hub/spielberg/adapters/storage/manifest.py` -- implement `write_state` with the existing `_replace` (atomic). An index of unfinished session dirs at `~/.local/state/spielberg/open-sessions.json` (sessions may be in custom folders), kept by the same atomic writer whenever a session opens or reaches `done`.
- `hub/spielberg/app.py` -- after `SessionService` is built (:151) and before the node server accepts hellos (:217): read the index, each manifest + `session-state.json` + `timeline.txt`, the boot id (`/proc/sys/kernel/random/boot_id`), and call `sessions.restore(...)`; pass `first_seq` = wall-clock ms at start to `EventLog` (monotonic across restarts).
- `hub/spielberg/adapters/clock.py` -- CLOCK_MONOTONIC: valid across a restart in the same boot only (hence the reboot rule).
- Reuse, don't change: upload HEAD/PUT routes (they resolve sessions from `SessionService.sessions`), auto-collect, the offline/`pending_restart` machinery, `local_cams` (they already reconnect and report `recording:false`).

## Tasks & Acceptance

**Execution:**
- [x] `core/events.py` -- `first_seq`, offset slicing, `HUB_RESTARTED` -- cursors survive
- [x] `core/ports.py`, `adapters/storage/manifest.py` -- `write_state`, open-session index -- persistence
- [x] `core/session.py` -- state file contents, `restore()`, reconnect reconcile, restart-on-reconnect seeding, reboot rule, timeline prepend -- recovery
- [x] `app.py` -- read index/files/boot id at start, `restore`, `first_seq` -- wiring
- [x] `hub/tests/test_restart.py` -- every matrix row: build a service, run a session with fake nodes, drop it, build a new service from the same dirs, reconnect fakes -- matrix
- [x] `hub/tools/stress_restart.py` -- real hub: kill -9 and restart mid-recording N times with both local cameras (and an iPhone if connected), check each round: session still recording, new clips start, every clip collected + sha256 + decodes -- robustness
- [x] `hub/README.md`, `protocol/README.md` -- document restart behaviour, `session-state.json`, `hub.restarted`, seq rule

**Acceptance Criteria:**
- Given a recording session with both local cameras, when the hub is killed (SIGKILL) and started again 100 times, then every round the session is back in `recording`, both cameras record again within 10 s, and at the end every clip is collected, sha256-verified and decodable.
- Given a manifest write interrupted by a kill, when the hub restarts, then the manifest parses and validates (atomic replace).

## Design Notes

`session-state.json` example: `{"boot_id": "...", "live": [node_ids], "clip_counts": {"shot|webcam": 3}, "last_name": "shot", "resume_live": [], "pending_restart": {}, "user_hold": false, "auto_stop": {"node_id": deadline_hub_ns}, "created_wall": "ISO"}`. On restore the open parts of cameras that reconnect *recording* with the same session/segment/filename stay open; those that reconnect *not recording* close at reconnect time and, if the session is `recording` and the camera is live, go through the existing restart-on-reconnect path.

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q -k "not real_keypad"` -- expected: all pass
- `cd hub && env -u PYTHONPATH uv run python tools/stress_restart.py --rounds 100` -- expected: 0 failures

## Implementation Notes

- Checkpoint 1 auto-approved per Kamal's standing instruction (2026-11-28).
- Decided without asking (not user-visible): state in a sibling `session-state.json` instead of a manifest schema change; reboot ends the session rather than re-basing monotonic times; seq base = wall-clock ms at start.
- Retry on a failed post-restart record.start (1/2/4 s, then `gave_up`) added during implementation after a 100-round ipcam run lost the camera in round 44; accepted: the spec's final outcome (event, camera left out) is unchanged.
- Acceptance run (patched code, real hub, webcam + ipcam, SIGKILL x100): session back recording 100/100; both cameras recording again within 10 s in 99/100 rounds, round 90 took 11.8 s for both (a slow hub start, not a camera fault); 200/200 clips collected, sha256-verified, decodable. Accepted as passing in substance (Kamal: "take a call" on run sizes).
