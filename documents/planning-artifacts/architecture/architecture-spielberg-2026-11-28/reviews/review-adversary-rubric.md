---
type: architecture-review
target: ../ARCHITECTURE-SPINE.md
lenses: [adversary, rubric, reconcile]
inputs: [ARCHITECTURE-SPINE.md, specs/spec-spielberg/SPEC.md, specs/spec-spielberg/stack.md]
created: '2026-11-28'
---

# Review — Architecture Spine, Spielberg (adversary + rubric + reconcile)

**Verdict:** The paradigm is sound and most invariants are right, but it is not ready to hand to epics. Several decisions that both nodes, or the hub and both nodes, must agree on are left open: which clock domain timestamps use, what a node does when the link drops or the hub restarts, how segments and the per-camera `live` flag interact, how the screen fits the session state, how the keypad works with no agent, and the upload URL/resume contract. Two spec constraints were dropped: master and scratch audio, and the 4K default. Each fix below is a rule of one to three lines added to the spine.

Severity scale: **critical** = a 3–4 h shoot can be lost or sync is impossible even when every AD is obeyed; **high** = two epics will build incompatible behaviour; **medium** = likely rework or a spec gap; **low** = tidy-up.

---

## Critical

### F1 — Node behaviour on link loss and hub restart is undefined, and AD-1 as written causes footage loss (adversary: iOS node vs Android node; hub core vs nodes)

- **Hole:** AD-1 says "On reconnect, a node obeys the hub's current state." It does not say what a node does *while* disconnected, and the hub keeps session state only in memory.
  - One team stops recording on WebSocket close, as a safe default. The other keeps recording. Both obey every AD.
  - If the hub daemon restarts mid-shoot (crash, `systemd` restart), its core comes back `idle`. Every node reconnects, "obeys" `idle`, and stops recording. A Wi-Fi blip or a hub bug ends the shoot on all four phones, with no warning (this breaks the CAP-2 "no loss without warning" promise).
- **Fix:** add **AD-13 — Recording survives the link.**
  - (a) A node that loses the hub keeps its current recording state and keeps retrying the connection. It never stops recording because the link dropped.
  - (b) A node's `hello` on reconnect reports `{recording, segment_index, part, session_id}`.
  - (c) On startup the hub reloads any session whose manifest is not `done` and resumes that state. It never commands a stop just because it lost its own state.
  - (d) The node link has a heartbeat (interval in `hub.toml`). A missed heartbeat emits a `DEVICE_OFFLINE` event to the log.

### F2 — The clock domain for timestamps is not pinned, so iOS and Android can both comply and still be unalignable (adversary: iOS node vs Android node; RECONCILE CAP-9)

- **Hole:** AD-7 requires NTP-style samples and keeps "the raw device timestamp and its offset sample" side by side. It does not require the clock used in the sample to be the *same clock* that stamps the frames. It also does not define what a part's start time *is*.
  - An iOS build could sample `Date()` or `CACurrentMediaTime` and stamp the part with the `didStartRecording` callback time.
  - An Android build could sample `elapsedRealtimeNanos` and stamp the first frame's `SENSOR_TIMESTAMP`.
  - Both builds follow AD-7, but the error between them is tens to hundreds of ms, against a 33 ms budget.
- **Fix:** tighten AD-7.
  - (a) Each node declares one `device_clock` in its capability report: iOS = host time (`mach_absolute_time` in ns, the capture session's clock converted with `CMSyncConvertTime`); Android = `SystemClock.elapsedRealtimeNanos` (with `SENSOR_INFO_TIMESTAMP_SOURCE == REALTIME`, otherwise report `UNSUPPORTED`/degraded).
  - (b) `clock.sample` device-side times and every `*_device_ns` must come from that same clock.
  - (c) A part's `start_device_ns` is the presentation timestamp of its **first video frame written**, and `end_device_ns` is the PTS of its last frame. It is never a callback or command time.
  - (d) The hub computes `*_hub_ns` from the nearest-bracketing offset samples, never the node.

---

## High

### F3 — Segment numbering versus the per-camera `live` flag is ambiguous (adversary: MCP adapter vs keypad adapter; core vs nodes)

- **Hole:** AD-8 says "the hub assigns a segment index on every start or resume ... shared across all live devices." CAP-5 lets the agent start and stop *any subset* at any time. Nothing says:
  - whether `start_recording([redmi])` while the iPhone 17 is recording in segment 3 puts the Redmi in segment 3 or bumps everyone to segment 4;
  - whether `stop_recording` on every camera moves the session to `paused`, keeps it `recording` with no live cameras, or moves it to `ended`;
  - which cameras a keypad resume restarts: the ones live before the pause, or all connected cameras.

  The MCP and keypad adapters, and the manifest writer, will each pick differently.
- **Fix:** tighten AD-1/AD-8.
  - (a) A segment is a **session-wide** interval between a start/resume and a pause/end. Turning a camera on or off mid-segment does not change the index; that camera simply has parts that cover part of the segment.
  - (b) The `live` set is core state, changed only by `start_recording`/`stop_recording` (agent) and keypad start. A keypad resume restores the `live` set from before the pause.
  - (c) While `recording`, an empty live set is legal: the state stays `recording` and the screen and markers continue.
  - (d) Multi-device commands are not atomic. They return per-device results `[{device, ok | error}]` using the AD-10 error shape.

### F4 — Screen recording's relationship to session state is undefined (adversary: screen adapter vs storage adapter vs core)

- **Hole:** AD-2 makes the screen keypad-only and AD-8 says segment indexes are "shared across ... the screen". Nothing says:
  - what the screen toggle does in `idle`/`armed`/`ended` (no session folder exists, so where does the file go?);
  - whether a keypad pause stops the screen (CAP-6 says pause "stops every device");
  - whether resume restarts the screen;
  - how `splitmuxsink` size/time splits map to `_p<NN>`.

  The screen adapter, the storage adapter and the core state machine will each answer differently.
- **Fix:** add a rule to AD-2.
  - (a) The screen is a pseudo-device `label=screen` with its own `screen_on` flag in the core, toggled only by the keypad.
  - (b) It records only while the session is `recording`. A toggle in any other state just sets the flag, which then applies at the next start/resume. Pause and end stop it; resume restarts it if `screen_on`.
  - (c) Each `splitmuxsink` fragment is a part (`screen_s<NNN>_p<NN>`), written directly into the session folder.
  - (d) Part times come from a GStreamer pipeline clock set to `CLOCK_MONOTONIC` (`GstSystemClock clock-type=monotonic`), so the PTS→`hub_ns` mapping is the identity plus the pipeline base time, which the adapter records per part.

### F5 — Upload, snapshot and resume HTTP contract is outside `protocol/` (adversary: iOS uploader vs Android uploader vs storage adapter)

- **Hole:** AD-5 covers JSON messages and the manifest, but not the HTTP `PUT` surface.
  - Nothing fixes the URL path, how a snapshot `PUT` is correlated with the `get_snapshot` request, how a node learns how many bytes the hub already has (`Content-Range` alone gives no resume point), or when a file counts as complete or verified.
  - Each node will invent its own scheme.
  - Nothing says who may delete the phone copy. If one node deletes after a `200` and the hub's write later fails, the 4K original is gone.
- **Fix:** extend AD-4/AD-5.
  - (a) `protocol/http.md` (or OpenAPI) is normative and defines `PUT /sessions/{session_id}/files/{filename}`, `HEAD` on the same path returning the committed byte count, and `PUT /snapshots/{request_id}`.
  - (b) A file is complete when the hub has verified the size and a SHA-256 sent in a `file.complete` message. The hub then emits `file.collected`.
  - (c) Nodes **never delete** recordings in v1. Deleting is a manual step the user takes once the manifest marks every part collected.

### F6 — Keypad-only sessions are impossible as specified (RECONCILE: CAP-6 success, keypad buttons)

- **Hole:** CAP-6's success test is "a whole session runs from keypad buttons alone", and stack.md lists four buttons: start, pause/resume, end, screen.
  - The state machine has `idle → armed` only through the agent's `create_session`, which needs an agent-chosen folder. What a keypad start does in `idle` is undefined.
  - Collection (`ended → collecting`) happens only through the agent's `collect_files`, so nothing collects after a keypad-only shoot.
  - It is also undefined what keypad start does in `armed` (start with which cameras?) and in `recording`.
- **Fix:** add a rule to AD-2.
  - (a) Keypad start in `idle` creates a session in `default_session_dir` from `hub.toml`, with every connected camera live, then starts recording. In `armed` it starts recording with the armed live set (or all cameras if the agent set none). In `recording`/`paused` it does nothing and logs the press.
  - (b) `ended` moves to `collecting` automatically, unless `hub.toml` sets `auto_collect=false`. `collect_files` remains the agent's manual trigger and retry.
  - (c) Map each of the four buttons explicitly to an event type in the log.

### F7 — Master and scratch audio dropped (RECONCILE: Constraints, CAP-9)

- **Hole:** The spec says the iPhone 17 records the **master audio** from a DJI-style wireless mic, every phone records **scratch audio**, and CAP-9 relies on scratch audio for alignment. The spine never mentions audio. It is missing from the capability report (AD-9), `camera.configure`, the manifest and the iOS epic. The two nodes can legitimately ship with or without an audio track, and the iOS node may record from the built-in mic while the DJI receiver is plugged in.
- **Fix:** add a rule to AD-9.
  - (a) Every video part includes an audio track; the capability report lists `audio_inputs`.
  - (b) `camera.configure` accepts `audio_input`. If it is set and not available, the node returns `UNSUPPORTED` (no silent fallback to the built-in mic).
  - (c) The manifest marks one device's audio as `master` (default `iphone17`). The node reports the active audio route in `health.report`, and a route change (the mic disconnecting) is a health warning.

---

## Medium

### F8 — Two owners of "is this low?" and no session window for signing expiry (adversary: node health vs core; RECONCILE: signing expiry, warning before loss)

- **Hole:** AD-10 defines `STORAGE_LOW`, `BATTERY_LOW` and `SIGNING_EXPIRING`, but not who evaluates the thresholds. Either node could raise warnings with its own thresholds, or the hub could; you get double or missing warnings. "Expires within the session's window" needs a planned duration that `create_session` doesn't take. The storage estimate needs bitrate × remaining time, which only the hub knows across settings.
- **Fix:** add to AD-11.
  - (a) Nodes report raw values only (`battery_pct`, `charging`, `free_bytes`, `thermal_state`, `signing_expires_at` read from `embedded.mobileprovision` `ExpirationDate`, with install+7d as a fallback).
  - (b) The core alone evaluates the thresholds in `hub.toml` and emits warnings.
  - (c) `create_session` takes `planned_duration_s` (default 4 h). The core warns at create, at start, and periodically whenever `free_bytes < est_bitrate × remaining`, `signing_expires_at < now + remaining`, or the battery is low and not charging.
  - (d) The hub's own session-disk free space is checked the same way (about 200 GB per 4-phone session).

### F9 — Mid-recording settings changes: parts versus rejection (adversary: iOS node vs Android node)

- **Hole:** AD-8 lets a node split parts only "because of a file cap". A lens change on Android Camera2 may need a session reconfigure, which on some paths means a new file. A resolution or fps change mid-recording needs a new file on both platforms. One node will reject with `INVALID_STATE`, another will silently split, and the manifest won't explain the split.
- **Fix:** tighten AD-8/AD-9.
  - (a) A node may start a new part for any node-side reason, and gives the reason (`file_cap | reconfigure`).
  - (b) Lens, zoom and locks changed while recording must not stop the recording. If the platform can only do it by starting a new part, it does so and reports the reason; if it cannot do it at all, it returns `UNSUPPORTED`.
  - (c) Resolution, fps and codec changes while recording return `INVALID_STATE`.
  - (d) Every applied settings change is a timestamped `settings.changed` fact in the manifest.

### F10 — The 4K target and the default configuration owner are missing (RECONCILE: 4K target)

- **Hole:** Nothing says who chooses the format when the agent doesn't configure. iOS might default to 1080p (the `AVCaptureSession` preset) and Android might pick the highest the probe returns.
- **Fix:** in the Consistency Conventions, set the hub default to 3840×2160 @ 30 fps HEVC; if the capability report lacks 4K, use the highest it reports. The hub sends an explicit `camera.configure` to every node at `create_session`, so node defaults never matter.

### F11 — The iOS foreground and screen-awake constraint is not in the spine (RECONCILE)

- **Hole:** The spine mentions the foreground constraint only as a reason for AD-4. Nothing requires the iOS node to keep the idle timer disabled while connected (not just while recording), or to stay in the foreground during collection: 40–52 GB over Wi-Fi from a backgrounded app will stall. Nothing makes leaving the foreground visible to the agent.
- **Fix:** add a line to the AD-13 proposed in F1: the iOS node sets `isIdleTimerDisabled` for as long as it is connected or uploading, and sends `app.backgrounding` before suspension where iOS allows it. Losing the WebSocket is the authoritative `DEVICE_OFFLINE`. Collection on iOS is foreground-only.

### F12 — The manifest has two authors: core model versus storage adapter (adversary: core vs storage adapter)

- **Hole:** The core holds the "segment registry" and the "manifest model", but AD-6 says "the hub's storage adapter records" node facts. Segment and part data can be shaped in both places.
- **Fix:** restate AD-6: the core is the only author of manifest content; node facts flow into the core through `NodeLink`. The storage adapter only serialises the core's model with atomic replace, validated against `protocol/manifest.schema.json` before `rename`.

### F13 — The USB collection fast path was dropped (RECONCILE: stack.md Collection)

- **Hole:** stack.md says "Wi-Fi pull by default, with USB as the fast path". The spine allows only node HTTP `PUT`. A USB path (`adb pull` or an iOS file-sharing pull) would land files through a door the storage adapter doesn't know about, and no manifest entry would mark them collected.
- **Fix:** either mark USB collection Deferred explicitly, or add a rule: files dropped into the session folder by any route are adopted by `collect_files`, which verifies size and hash against the node's part list and marks them collected.

---

## Low

### F14 — Version handshake is one-sided

AD-5 has only the node reject an unsupported major version. A weekly re-sign means the iOS app and the hub drift. **Fix:** the first frame is `hello {v, node_id, label, app_version}`. The hub rejects an unsupported major version with `UNSUPPORTED` and logs an event, so a stale node is visible to the agent.

### F15 — The `paused → ended` transition is keypad-only, without a stated reason

The state diagram lets only the keypad end from `paused`. Can the agent call `end_session` during a `user_hold`? **Fix:** state it. Either the agent's end is allowed in `paused` (it doesn't record anything, so precedence isn't violated) or it returns `USER_PAUSED`. Pick one.

### F16 — Operational envelope gaps

Deployment (a `systemd --user` unit) and config are decided. Not covered:
- The unit needs the graphical session's D-Bus and Wayland. Order it `After=graphical-session.target`, and note that no lingering means no hub without a login.
- The LAN port and the ufw rule.
- Behaviour on screen lock/blanking (already a first-build check in stack.md).

**Fix:** a single "Operations" line listing these as decided or as first-build checks.

---

## Rubric summary

| Check | Result |
| --- | --- |
| Fixes real divergence points for each epic | Partly. Hub core: F1/F3/F6/F12. Keypad+screen: F4/F6. iOS vs Android nodes: F1/F2/F7/F9/F11. Sync: F2. Collection: F5/F13. |
| Every AD rule enforceable and prevents its divergence | AD-1 (F1), AD-7 (F2) and AD-8 (F3/F9) are not tight enough to prevent the divergence they name. The others are fine. |
| Nothing Deferred lets units diverge | OK. The Android recording API is node-local, provided F9 is adopted. "Clock re-sync interval as a tunable" is fine if the hub dictates it in `session` config (put it in `hub.toml`, sent to nodes). |
| CAP-1..CAP-9 covered | All mapped. CAP-2 is incomplete (F8), CAP-6 fails its success test (F6), CAP-7 lacks state rules (F4), and CAP-9 lacks audio and clock domain (F2/F7). |
| Operational envelope | Deployment and config decided. Dev/prod is N/A for a personal tool. Operations is partial (F16). |

## Reconcile summary (SPEC → spine)

| Spec requirement | Status |
| --- | --- |
| Scratch audio on every phone | Dropped (F7) |
| Master audio on iPhone 17 from wireless mic | Dropped (F7) |
| 4K target | Dropped (F10) |
| iOS foreground and screen awake | Only implicit (F11) |
| Signing expiry in health, warn within the session window | Code exists, but no owner or window (F8) |
| Keypad buttons start / pause-resume / end / screen | Partial; keypad-only session impossible (F6) |
| No shoot lost without warning first | Contradicted by AD-1 reconnect semantics (F1); thresholds unowned (F8) |
| Pause ends segment, resume starts new; Android file cap | Covered (AD-8), with ambiguity (F3/F9) |
| Full-quality video stays on phones during the shoot | Covered (AD-4 by implication); add "uploads only in `collecting`" to AD-4 |
| Keypad overrides agent; screen keypad-only | Covered (AD-2) |
| 3–4 h, 1-frame sync | Needs F2 |
