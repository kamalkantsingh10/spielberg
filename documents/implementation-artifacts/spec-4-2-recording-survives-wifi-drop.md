---
title: 'Story 4.2: Recording survives a Wi-Fi drop'
type: 'feature'
created: '2026-11-29'
status: 'done'
baseline_commit: 'cbf42f3eac0e9e20447a57cbb2522f4d25109602'
route: 'dispatch'
review_loop_iteration: 0
context: ['{project-root}/documents/implementation-artifacts/epic-4-context.md', '{project-root}/protocol/README.md']
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** When a phone drops off Wi-Fi the hub only notices after uvicorn's 20–40 s keepalive, the agent gets no clear "offline" signal, and after the phone reconnects nothing brings it into line: a phone that was paused or ended while away keeps recording, and nobody is told what the hub did with it.

**Approach:** A configurable heartbeat on `/node` marks a silent camera offline quickly and logs `DEVICE_OFFLINE` while it matters; on every reconnect the hub reconciles the camera against the current session (keep / restart / stop) and logs one `node.reconciled` event saying what it did. The phone side already keeps recording and queues its events (AD-13): verify, don't rebuild.

## Boundaries & Constraints

**Always:** a camera is never stopped because the link dropped; only the session's own state (paused, ended) may stop it on reconnect. Reuse the Story 4.3 reconcile/restart machinery (`_reconcile_restored`, `pending_restart`, `_restart_on_reconnect`, `_stop_stray`) rather than a second path. Heartbeat values live in `hub.toml`.

**Never:** clock sync; changes to how the iPhone records or queues events unless a test shows a gap; Android.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| Silent drop | camera stops answering pings mid-recording | within `offline_after_s` (default 15 s) the socket is closed, `node.disconnected`, and (camera live in an open session) `device.offline {code: DEVICE_OFFLINE}`; it stays in the live set, part stays open | — |
| Back, same clip | session `recording`, phone reconnects recording that session+segment | part kept open, queued part events land with `age_ms`; `node.reconciled {action: kept}` | — |
| Back, not recording | session `recording`, live camera reconnects not recording | its open part closed (end = the disconnect time, `estimated`), camera restarted as its next clip; `node.reconciled {action: restarted}` | restart fails → existing retry/gave_up |
| Paused while away | session `paused`, phone reconnects still recording | `record.stop` sent; part ends normally; `node.reconciled {action: stopped, reason: paused}`; not restarted until the keypad resume | — |
| Ended while away | session `ended`/`collecting`, phone reconnects recording it | `record.stop`; then collected as usual; `node.reconciled {action: stopped, reason: ended}` | — |
| Resumed while away | paused → resumed while offline, phone reconnects recording the old clip | stop the old clip, start its next clip (it is in `resume_live`/`pending_restart`) | — |
| No handshake | socket opens, no `hello` within 10 s | closed with `UNSUPPORTED` "no hello" | — |
| Not live | camera not in the live set reconnects idle | `node.reconciled {action: none}` only if it had an open part, else nothing | — |

</frozen-after-approval>

## Code Map

- `hub/spielberg/adapters/nodes/ws.py` -- `handle()` (363-410) loops on `ws.receive()`; no handshake timeout or idle timeout. Add the hello timeout here. Half-open detection today is uvicorn's ws keepalive (`app.py:223`, `ws="websockets-sansio"`, defaults 20 s/20 s): pass `ws_ping_interval=heartbeat_s`, `ws_ping_timeout=offline_after_s - heartbeat_s` from config. Disconnect path: `_link_closed` (351-359) → `conn.closed()` → `core/registry.py` `_disconnect` (194-212).
- `hub/spielberg/config.py` -- add `heartbeat_s` (5) and `offline_after_s` (15), validated like `command_timeout_s` (33-36, 144-145); `offline_after_s > heartbeat_s`.
- `hub/spielberg/core/session.py` -- `_on_node_disconnect` (1500-1503): log `device.offline` (code DEVICE_OFFLINE, last part, session) when the camera is live in an open session; remember the disconnect hub_ns per node. `on_node_ready` (1839-1853) → `_reconcile_restored` (1796-1835) is gated at 1806 on `restored_open`/`timeline_anchor` (restart only): widen it to every reconnect of a camera that is live, has an open part, or whose `recording_state` names a known session; add the paused/ended stop (reuse `_stop_stray`'s record.stop) and the `node.reconciled` event. `_pause` (918-922) drops offline cameras from `resume_live`: a camera that was recording but offline at the pause must instead be stopped on reconnect and kept for the resume.
- `hub/spielberg/core/events.py` -- `DEVICE_OFFLINE_EVENT = "device.offline"`, `NODE_RECONCILED = "node.reconciled"`.
- `ios/Sources/Spielberg/HubClient.swift` -- no change expected: `linkLost()` (683-702) never stops recording; ping 5 s; backoff `min(2^n, 10)` s; hello carries `recording_state`; part events queued and flushed with `age_ms` (598-630).
- `hub/tools/fake_node.py` -- add a `--drop-after S --down S` mode (stop answering pings / reconnect later, keep "recording") for tests and the stress run.

## Tasks & Acceptance

**Execution:**
- [x] `config.py`, `app.py`, `adapters/nodes/ws.py` -- heartbeat settings, hello timeout -- quick offline
- [x] `core/events.py`, `core/session.py` -- `device.offline`, widened reconcile, paused/ended stop, `node.reconciled` -- bring into line
- [x] `hub/tests/test_reconnect.py` -- every matrix row with fake nodes and a fake clock -- matrix
- [x] `hub/tools/stress_reconnect.py` -- real hub + fake phone node(s): 20 drop/reconnect cycles (Kamal: size runs by judgement) across recording, paused, resumed and ended; check every clip collected, no stray record.stop while recording, every cycle reconciled once -- robustness
- [x] `hub/README.md`, `protocol/README.md`, `ios/README.md` -- document heartbeat, events, reconcile rules, and the on-phone check (Wi-Fi off 60 s mid-recording)

**Acceptance Criteria:**
- Given a real hub and a fake phone, when it drops and returns 20 times across recording, paused, resumed and ended states, then every cycle gives exactly one `node.reconciled` with the matrix action, no `record.stop` is sent while the session records, and every clip is collected and sha256-verified.
- Given an iPhone recording, when Kamal turns its Wi-Fi off for 60 s and on again, then the clip is continuous and the hub logs `device.offline` then `node.reconciled {action: kept}` (manual check, batched with the other phone steps).

## Verification

**Commands:**
- `cd hub && env -u PYTHONPATH uv run pytest -q -k "not real_keypad"` -- expected: all pass
- `cd hub && env -u PYTHONPATH uv run python tools/stress_reconnect.py --rounds 20` -- expected: 0 failures

## Implementation Notes

- Checkpoint 1 auto-approved per Kamal's standing instruction (2026-11-28).
- Decided without asking: heartbeat via uvicorn's websocket ping (configured) rather than a protocol-level message (no protocol change); defaults 5 s ping / 15 s offline; local cameras are in-process, so their "drop" is the hub restart already covered by 4.3.
- Implemented 2026-11-29. Also decided without asking:
  - "first contact after a hub restart" is a node_id this process hasn't handshaken with yet; those keep the 4.3 rules (never stopped, even when the session is paused/ended), so the 4.3 reboot test still holds. Paused/ended stops apply only to reconnects within one hub run.
  - A camera offline at a keypad pause stays in `resume_live` (still `not_stopped` in `session.paused`); a camera whose stop failed while connected is still dropped from it, as before.
  - The `restarted` path takes the camera out of the live set at reconcile time (not in the restart task), so a queued `part.ended` can't cancel the auto-stop the restart carries on. The restart retry (1, 2, 4 s, `gave_up`) now also covers reason `reconnect`.
  - A node split (`part.started` part > 1 of the camera's latest clip) while the session records puts the camera back in the live set instead of drawing a stray `record.stop`; needed for queued `_p2` events after a drop. Story 4.4 may want to own this properly.
  - "Resumed while away" sends one `record.stop` for the old clip while the session records (the matrix asks for it); the stress run expects exactly that one, and none in `kept` cycles.
  - `timeline.txt` gets a `↺ <label> back` line per `node.reconciled`.

## Review Triage Log

| # | Finding (layer) | Verdict | Evidence | Route |
|---|---|---|---|---|
| 1 | Auto-stop-due early return in `_restart_on_reconnect` skips the record.stop of the old clip: camera keeps recording (blind) | medium | early return before the new stop | patch |
| 2 | Resumed-while-away restart reason "reconnect after resume" not in RETRIED_RESTARTS: no retries; reasons disagree (blind, edge) | medium | `_reconcile_one` keeps the resume entry without a reason | patch |
| 3 | record.stop result ignored; retries resend stop from stale hello state (blind, edge) | medium | start sent regardless | patch |
| 4 | After a hub restart a camera recording another segment of the session is now stopped (4.3 regression) (blind, VG) | high | recording branch runs before the restored keep-branch | patch |
| 5 | Superseded socket (phone back before the heartbeat fires): no device.offline, no drop time (blind) | medium | registry disconnect sink skips superseded; likely the common Wi-Fi case | patch |
| 6 | Pause in the half-open window: stop times out -> camera dropped from resume_live (edge) | medium | `_pause` treats only disconnected as offline | patch |
| 7 | Camera in pending_restart drops: no device.offline (edge) | low | condition misses pending_restart | patch |
| 8 | hello then no capabilities.report held open (edge) | low | timeout covers AWAIT_HELLO only | patch |
| 9 | offline_after_s just above heartbeat_s accepted (0.1 s pong timeout) (blind) | low | validation `>` only | patch |
| 10 | Docs: stopped/"not live" and none outcomes, offline_s/closed fields, events.py comments, hello timeout listed as config (blind) | low | read | patch |
| 11 | Tests: not-live stop branch, timeline text per action, offline_s value, offline-while-paused, stale-session stop; tidy pytest import and arrival var (VG, blind) | gap | mutation runs passed | patch |
| 12 | Queued _p2 after a paused reconcile stop gets a second stop + stray event (edge) | low | benign duplicate | reject |
| 13 | Stress tool fixed sleeps/loose bounds/cleanup; fake_node drop mode ignores flags / no reconnect retry; close() swallows cancel (blind, edge) | low | dev tools | reject |
| 14 | AC "no record.stop while recording" vs resumed-while-away stop (edge, blind) | false | the frozen matrix requires that stop; stress checks kept cycles only | reject |
- Verified after review fixes: 281 hub tests; `stress_reconnect.py --rounds 20` 0 failures (recording/paused/resumed/ended, 32/32 clips collected and sha256-verified). Still owed: Kamal's on-phone check (iPhone Wi-Fi off 60 s mid-recording), batched with the other phone steps.
