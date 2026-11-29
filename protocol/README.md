# protocol/

The single source of truth for everything that crosses between the hub and the phones (AD-5).
The hub validates every inbound frame against these files at runtime; the iOS and Android
nodes must produce frames that pass the same schemas. A message change lands here first, in
the same change as every implementation it affects.

| File | What it defines |
| --- | --- |
| `messages/envelope.schema.json` | `{v, type, id}` carried by every message. `v` is `"MAJOR.MINOR"`. |
| `messages/hello.schema.json` | First frame, node -> hub |
| `messages/hello.ack.schema.json` | Hub's reply to a valid hello |
| `messages/capabilities.report.schema.json` | Second frame, node -> hub: what the hardware really does |
| `messages/error.schema.json` | Error reply, wraps the AD-10 shape. Also a node's failure answer to a command (same `id`) |
| `messages/camera.configure.schema.json` | hub -> node: any of format `{width, height, fps, codec}` (all four or none), `zoom` + `zoom_duration_s`, `locks {focus?, exposure?, white_balance?}`; `UNSUPPORTED` outside the report, `INVALID_STATE` for a format change while recording |
| `messages/record.start.schema.json` | hub -> node: `{session_id, segment_index, filename}`; the node records exactly that file |
| `messages/record.stop.schema.json` | hub -> node: `{session_id}`; ok if not recording; a different session's (orphan) recording is stopped too |
| `messages/reply.schema.json` | node -> hub: `{ok: true, applied?}` under the command's `id`; `applied` = the camera.configure values in effect |
| `messages/snapshot.request.schema.json` | hub -> node: `{request_id, max_width?, quality?}`; reply at once, then `PUT /snapshots/{request_id}` with the JPEG (`http.md`) |
| `messages/preview.start.schema.json` | hub -> node: `{max_width, fps, ttl_s}`; start or renew the monitor preview: reply at once, then `PUT /preview/{node_id}` a JPEG every 1/fps s until the ttl lapses (`http.md`) |
| `messages/preview.stop.schema.json` | hub -> node: stop the monitor preview now (ok if none runs) |
| `messages/session.status.schema.json` | hub -> node, informational: `{session_id\|null, state, user_hold}` of the latest session; sent on every change and after each handshake; reply `{ok}`, failures ignored |
| `messages/settings.changed.schema.json` | node -> hub: `{changes, source: "local", age_ms?}` when settings change on the phone itself (zoom taps) |
| `messages/part.started.schema.json` | node -> hub: `{session_id, segment_index, part, filename, start_device_ns?, age_ms?, reason?}` (1.4: `reason` `file_cap` / `reconfigure` on a split) |
| `messages/part.ended.schema.json` | node -> hub: `{session_id, segment_index, part, filename, bytes, end_device_ns?, age_ms?, reason?}` (1.4: `reason` `file_cap` / `reconfigure` / `stop` / `interrupted`) |
| `messages/collect.request.schema.json` | hub -> node: `{session_id, files:[{filename, start_hub_ns?}]}`; reply at once, then upload each file (`http.md`) |
| `messages/file.complete.schema.json` | node -> hub: `{session_id, filename, bytes, sha256}` after a file's last chunk; the hub verifies, then the file is collected |
| `messages/file.failed.schema.json` | node -> hub: `{session_id, filename, reason}`: missing on the phone, or the upload gave up |
| `messages/health.report.schema.json` | node -> hub (1.3): raw `{battery_pct?, charging?, free_bytes?, thermal_state?, audio_route?, signing_expires_at?}`, all nullable; after the handshake, every 30 s and on change. The hub judges, the node never does |
| `manifest.schema.json` | `manifest.json` in each session folder: session, devices by `node_id` (plus `screen`), state history, segments -> parts (named clips, with `collected`, `sha256`, `collected_wall`), markers, settings_changes, `user_hold` |
| `errors.json` | The AD-10 error object `{code, message, device?}` and the list of codes |
| `http.md` | HTTP routes for binaries (snapshots, preview frames, clip uploads) |
| `examples/` | Example frames, e.g. the real iPhone 17 Pro `capabilities.report` captured from the phone on 2026-11-28 (schema-tested in `hub/tests/`) |

Schemas are JSON Schema 2020-12 and reference each other by `$id`
(`https://spielberg.local/protocol/...`; nothing is fetched, the hub loads them from disk).
Message file names are `<type>.schema.json`.

## Wire rules

- One WebSocket per node at `ws://<hub>:<node_port>/node`, found via mDNS `_spielberg._tcp`
  (TXT `v=1` = protocol major). JSON **text** frames only.
- Handshake: node sends `hello`, hub answers `hello.ack` (same `id`), node sends
  `capabilities.report`. Only then is the device listed.
- **Heartbeat (Story 4.2):** the hub sends WebSocket pings every `heartbeat_s` (hub.toml,
  default 5 s) and closes a socket that hasn't answered within `offline_after_s` (default 15 s);
  every WebSocket stack answers pings by itself, so nodes need nothing new. A socket that hasn't
  sent both `hello` and `capabilities.report` within 10 s (fixed, not configurable) gets `error
  {code: UNSUPPORTED}` "no hello" / "no capabilities.report" (`id` null) and is closed.
  Nodes may ping too (the iOS app does, every 5 s).
- The hub supports protocol major `1`. Any other major gets `error {code: UNSUPPORTED}` and the
  socket is closed.
- A frame that isn't JSON, fails its schema, or arrives out of order gets
  `error {code: UNSUPPORTED}` naming the problem, then the socket is closed. An error reply
  carries the offending frame's `id`, or `null` if none could be read.
- An `error` reply's `id` is `null` when the offending frame had no readable id; every other
  message carries a string `id`.
- Schemas are strict (`additionalProperties: false`). Hub and nodes ship together, and any new
  field or type needs a matching hub update: bump the minor version for additive changes, the
  major version for breaking ones.
- Current version: **1.4** (1.1 added `preview.start` / `preview.stop`, 1.2 added
  `session.status`, 1.3 added `health.report`, 1.4 the optional `reason` on `part.started` /
  `part.ended`). The hub stamps its own frames `1.4` and accepts any `1.x` from nodes; the iOS app sends `health.report` at `1.3` and its other frames at `1.0`, which is fine
  (a node that doesn't know a newer hub command answers it with an `error` or ignores it).
- JSON fields are snake_case; types are dotted `noun.verb`; times are int64 `*_hub_ns` /
  `*_device_ns`.

## Commands and node events

After the handshake the hub sends commands on the same socket. The node answers each one with
`reply {ok: true}` or `error {code, message}`, carrying the command's `id`. The hub waits
`command_timeout_s` (hub.toml, default 10 s); no answer counts as `DEVICE_OFFLINE`, and a late
answer is logged as `node.reply_unmatched`. Node events (`part.started`, `part.ended`,
`settings.changed`, `file.complete`, `file.failed`, `health.report`) carry their own fresh `id`.

- `record.start` / `record.stop`: the node sends `part.started` (or `part.ended`) first, then
  the `reply`. A node that loses the link keeps recording (AD-13) and sends any part events it
  missed after it reconnects, each with `age_ms` (milliseconds between the event and sending
  it); the hub dates the event `age_ms` before its arrival. A `part.started` the hub didn't ask
  for (after a timed-out start, or after the session ended) gets a `record.stop`. `hello.recording_state` carries `session_id`, `segment_index` and
  `part` while recording.
- **Clip names:** the hub chooses every file name: `<name>_<label>_<NN>.<ext>`, where `name` is
  the sanitised clip name from `start_recording` (lower-case `[a-z0-9-]`, up to 40 characters)
  and `NN` counts up from `01` per (name, label) within the session, e.g.
  `test-shot_iphone17_01.mov`. The node uses the name as is (the iOS app stores it in
  `Documents/<session_id>/`). A node that has to split a clip appends `_p2`, `_p3` and reports
  `part` 2, 3. Segment numbers are hub-internal: they appear in the manifest, not in file names.
- **Splits (1.4):** a node that splits a clip by itself sends `part.ended {part: N, reason}` for
  the closed file, then `part.started {part: N+1, reason}` for the next, with the same `reason`:
  `file_cap` (the file reached its size or length cap) or `reconfigure`. No frame is lost or
  duplicated across the split and each part is a complete file starting at 0. The hub treats it
  as the same recording continuing: the camera stays live, keeps its `duration_s` auto-stop and
  its clip is one clip in the timeline. If no `part.started` follows within 10 s, the hub logs
  `part.split_stalled` and takes the camera out of the live set (not while it is offline); a
  late `part.started` makes it live again with its original auto-stop deadline.
  `part.ended` without a `reason`, or with `stop` / `interrupted`, means the recording stopped.
  A pre-1.4 node that splits without a `reason` (the iPhone's MOV has no cap, so it doesn't) is
  not a seamless split: its `part.ended` takes the camera out of the live set and cancels its
  auto-stop; the following `part.started` (`part` > 1, its current clip) makes it live again,
  without the auto-stop. Send the `reason`. The local cameras split every `part_max_s`
  (hub.toml `[[camera]]`, default 3600 s) at a keyframe.
- **Timing is the hub's clock only.** A part starts at the `hub_ns` when `part.started` arrives
  and ends at the `hub_ns` when `part.ended` arrives (`start_hub_ns` / `end_hub_ns` in the
  manifest, plus `start_wall` / `end_wall` in local ISO-8601). `start_device_ns` /
  `end_device_ns` are optional raw node values (iOS: host time) and nothing depends on them.

### Camera settings (`camera.configure`)

Only the fields given change. The hub validates every request against the capability report
before sending it (`configure_camera` tool), and the node checks again.

- **Format:** `width`, `height`, `fps`, `codec` all together or not at all. Refused with
  `INVALID_STATE` while recording (the file would have to stop).
- **Zoom:** `zoom` in user units (0.5 = ultra-wide, 1 = wide; the report's `zoom.min/max/stops`).
  A lens change is a zoom to that lens's `zoom_factor`, so the recording never stops (the capture
  input is never swapped). `zoom_duration_s` (0 to 30, default 1) is how long the move takes;
  `0` is an instant cut. A new command cancels a ramp in progress.
- **Locks:** `locks {focus?, exposure?, white_balance?}`: `true` locks at the current value, `false`
  returns to continuous auto. A mode the camera doesn't support is `UNSUPPORTED`.
- The node replies `reply {ok: true, applied: {...}}` with the values actually in effect (e.g. the
  clamped zoom). The hub records each applied change as a `settings_changes` entry in the manifest
  (`source: "hub"`, plus `zoom_duration_s` for a zoom; the create_session default format too) and as event `settings.changed`. Nodes only send `source: "local"`.
- A zoom changed on the phone itself (zoom-stop tap, pinch) is sent as
  `settings.changed {changes: {zoom}, source: "local"}`, debounced to the final value (~0.5 s);
  queued during an outage like part events, with `age_ms`.

```json
{"v":"1.1","type":"camera.configure","id":"c4","zoom":4.0,"zoom_duration_s":3.0}
{"v":"1.0","type":"reply","id":"c4","ok":true,"applied":{"zoom":4}}
{"v":"1.1","type":"camera.configure","id":"c5","locks":{"focus":true}}
{"v":"1.0","type":"reply","id":"c5","ok":true,"applied":{"locks":{"focus":true}}}
{"v":"1.0","type":"settings.changed","id":"e3","changes":{"zoom":2},"source":"local"}
```

### Snapshots (`snapshot.request`)

The agent's `get_snapshot` sends `snapshot.request {request_id, max_width, quality}` (request_id
a fresh UUIDv4; `max_width` 160 to 1920, default 640; `quality` 0.3 to 0.95, default 0.7). The
node answers `reply {ok: true}` at once (or `error`, e.g. `INVALID_STATE` "camera not ready"),
then uploads one JPEG with `PUT /snapshots/{request_id}` (`http.md`). It works idle or recording
and never disturbs the recording. The capabilities report may name the frame source as
`snapshot_source` (`video_data_output` or `photo_output`).

```json
{"v":"1.1","type":"snapshot.request","id":"c6","request_id":"3b0c6a52-0d1e-4f7e-9a51-6c2f1d8e4b10","max_width":640,"quality":0.7}
{"v":"1.0","type":"reply","id":"c6","ok":true}
```

### Monitor preview (`preview.start` / `preview.stop`)

Kamal's monitor page (hub, `127.0.0.1:<monitor_port>`) shows a live low-res preview per camera. It
flows only while the page is open: while at least one monitor client has polled within the last
5 s, the hub sends each connected camera `preview.start {max_width: 480, fps: 2, ttl_s: 10}` and
renews it every 3 s. The node replies `reply {ok: true}` (or `error`), then pushes one JPEG about
every `1/fps` s with `PUT /preview/{node_id}` (`http.md`) until `ttl_s` after the latest
`preview.start`. So a closed page or a dead hub stops the previews on the phone by itself. When the
last client goes away the hub also sends `preview.stop`, and the node stops at once (`reply {ok:
true}`, also when nothing runs). Frames come from the snapshot latest-frame buffer, are encoded
off the capture queue, and are dropped (never queued) while the previous upload is in flight; a
preview never disturbs the recording. The hub keeps only the latest frame per device, in memory.

```json
{"v":"1.1","type":"preview.start","id":"c8","max_width":480,"fps":2,"ttl_s":10}
{"v":"1.0","type":"reply","id":"c8","ok":true}
{"v":"1.1","type":"preview.stop","id":"c9"}
{"v":"1.0","type":"reply","id":"c9","ok":true}
```

### Session status (`session.status`)

So the phone can show what the shoot is doing (a keypad pause only sends `record.stop`, which on
its own looks like "idle"), the hub tells every connected node the latest session's
`{session_id, state, user_hold}` whenever any of the three changes, and once to a node right
after its handshake (`session_id: null`, `state: "idle"` before the first session). It's a
normal command (the node answers `reply {ok: true}`), but informational: the hub sends it from
a background task, waits at most 3 s, never holds a session command on it, and ignores
failures (logged at debug). A node that doesn't know it may answer `error` or ignore it.

```json
{"v":"1.2","type":"session.status","id":"c10","session_id":"20261128-140322","state":"paused","user_hold":true}
{"v":"1.0","type":"reply","id":"c10","ok":true}
```

`session_id` is the hub's local `YYYYMMDD-HHMMSS`, with `-2`, `-3` ... when that folder already
exists (a new session in the same second).

### Health (`health.report`, 1.3)

Every node sends `health.report` with its **raw** values right after the handshake, every 30 s,
and (iOS) when the battery, thermal state or audio route changes. It is an event: no reply. Every
field is optional and nullable: a field left out keeps the value the hub last got, an explicit
null means unknown or not applicable (a local camera only reports `free_bytes`). Nodes never compare values with
thresholds (AD-11): the hub core does, against hub.toml `[health]` and the session's remaining
planned time, and logs `health.warning {code, device, message}` once when a warning starts and
`health.cleared` once when it stops holding (codes `STORAGE_LOW`, `BATTERY_LOW`,
`SIGNING_EXPIRING` from `errors.json`; the hub's own disk is device `hub`). A changed
`audio_route` (both values known) is logged as `health.audio_route {from, to}`, a `thermal_state` entering or leaving
serious/critical as `health.thermal {from, to}`; neither is acted on. A schema-invalid report gets
`error UNSUPPORTED` and the socket is closed, like any bad frame.

```json
{"v":"1.3","type":"health.report","id":"e5","battery_pct":15,"charging":false,"free_bytes":21474836480,"thermal_state":"fair","audio_route":"DJI Mic","signing_expires_at":"2026-12-04T10:12:00+01:00"}
{"v":"1.3","type":"health.report","id":"webcam-7","free_bytes":412316860416}
```

### Collection (`collect.request`)

When a session ends the hub moves it `ended -> collecting` by itself (`auto_collect` in hub.toml,
default true) and sends each camera `collect.request` for its parts that aren't collected yet. The
node replies `reply {ok: true}`, then uploads in the background (`http.md`: HEAD for the
committed bytes, then `PUT` chunks with `Content-Range`) and sends `file.complete {session_id,
filename, bytes, sha256}` after each file's last chunk, or `file.failed {session_id, filename,
reason}` (missing on the phone, upload gave up). The hub verifies size and SHA-256 and marks the
part `collected: true` (event `file.collected`), or logs `file.verify_failed` and leaves it
pending. When every part is collected the session is `done`. A device offline at collect time
stays pending and gets a new `collect.request` when it reconnects; `collect_files` re-sends the
requests by hand. The node never uploads while it records (a `record.start` pauses the upload
after the current chunk) and never deletes its copy. A new session may be created while an old
one is still collecting; file and part events route to their own session by `session_id`.

```json
{"v":"1.1","type":"collect.request","id":"c7","session_id":"20261128-140322","files":[{"filename":"test-shot_iphone17_01.mov"}]}
{"v":"1.0","type":"reply","id":"c7","ok":true}
{"v":"1.0","type":"file.complete","id":"e4","session_id":"20261128-140322","filename":"test-shot_iphone17_01.mov","bytes":61234567,"sha256":"9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"}
```

## Session folder

`<folder>/<session_id>/` is flat: `manifest.json`, `clips.csv`, `timeline.txt`,
`session-state.json` and the clip files (plus `<filename>.part` only while a file is in flight).
All four are rewritten atomically (temp file + rename) after every change.
`session-state.json` is hub-internal (not a protocol contract, no schema): what the hub needs
beyond the manifest to carry a session on after a restart (boot id, live set, clip counters,
pending restarts, auto-stop deadlines).
`timeline.txt` is for people, not parsers: one line per event in local `HH:MM:SS` with who did
it (hub/README.md, "Session folder"). `state_history` entries in the manifest may carry an
optional `actor` (`keypad`, `agent`, `monitor`, `hub`). `clips.csv` has one row per clip file:
`name,camera,file,start_wall,end_wall,duration_s,start_hub_ns,end_hub_ns,collected` (the end
fields are empty while it is recording; `collected` is `yes` or `no`).

**Keypad pause and the screen (Stories 2.2, 2.3).** Nothing on the wire changes: a keypad pause
just sends `record.stop` to the live cameras, and the resume sends `record.start` with a new
segment index and the next clip number (`shoot_iphone17_01.mov` -> `shoot_iphone17_02.mov`).
The manifest's `user_hold` is true while paused; the pauses and resumes are in `state_history`
(`paused`, `recording`). The hub's screen recorder is a pseudo-device: it appears under
`devices` as `"screen": {label: "screen", model: null, configured: null, kind: "screen"}` and
its parts have `node_id` and `label` `screen`, name `screen`, files `screen_<NN>.mp4` (NN per
session; a split every `part_max_s` adds `_p2`, `_p3`, with `part` 2, 3). It writes straight
into the session folder, so each part is `collected: true` as soon as it closes, with its size
and no `sha256`; it is never in a `collect.request`. `clips.csv` lists it with camera `screen`.
No wire message reaches the screen.

## Wi-Fi drop (Story 4.2)

Nothing on the wire changes. A node that loses the link keeps recording and queues its part
events (AD-13); the hub logs `device.offline {code: DEVICE_OFFLINE}` when the heartbeat drops a
camera the open session needs. On every reconnect the hub reconciles the camera from
`hello.recording_state` and logs one `node.reconciled {action: kept|restarted|stopped|none,
reason?, closed, offline_s?}` (`closed`: files whose open part the hub closed, end estimated;
`offline_s`: seconds since the drop). `device.offline` carries the error shape plus `node_id`,
`session_id`, `state` (the session's), `live` and `last_part`:

- session `recording`, node recording its current segment: `kept`, no command; the queued
  `part.*` events (with `age_ms`, also a `_p2` split) land in the same clip.
- session `recording`, node live but not recording: its open part is closed at the disconnect
  time (estimated) and it gets `record.start` with its next clip name: `restarted`. If it is
  still recording an older clip of the session (resumed while it was away): `record.stop`, then
  `record.start` of the next clip.
- session `paused`, or `ended` / `collecting`, node still recording it: `record.stop`, reason
  `paused` / `ended` (`stopped`); a paused one is restarted by the keypad resume, an ended one
  is collected as usual.
- session `recording`, node not live (its stop failed while away) but recording an older clip of
  it: `record.stop`, reason `not live` (`stopped`).
- node not recording but with an open part: the part is closed at the disconnect time (`none`;
  logged only then). Not live and nothing open: no event.

The link dropping never causes a `record.stop`; only the session's own state does.

## Hub restart (Story 4.3)

Nothing on the wire changes; the hub relies on what is already there. A node never stops
recording because the hub went away (AD-13), and after the restart the hub reloads every
unfinished session and reconciles each camera from its `hello.recording_state`:

- recording the same `session_id` and `segment_index` as its open part: the part stays open and
  the node's queued `part.*` events (with `age_ms`, also a `_p2` split) land in the same clip. No
  `record.stop` is sent.
- not recording (or recording something else): the hub closes its open part at the reconnect
  time and, if the session is recording and the camera was live, sends `record.start` with its
  next clip name (`..._02.mov`).
- `collect.request` is sent again on reconnect for a collecting session; `HEAD` answers the bytes
  already committed, so uploads resume.

A reboot of the hub machine (different kernel boot id) ends the session instead (actor `hub`,
reason `hub rebooted`): `*_hub_ns` from before the reboot aren't comparable with the new clock.

**Event seqs.** `get_events(since_seq)` seqs start at the hub's wall-clock milliseconds on every
start (never below the previous start + 10^9), so they increase across restarts and an old cursor keeps working. The first event after a
start that found unfinished sessions is `hub.restarted {reloaded, skipped, rebooted, boot_id}`.

## Example handshake

```json
{"v":"1.0","type":"hello","id":"1","node_id":"6f1c2a9e-3b7d-4c2e-9a1f-0d5e8b7c4a21","label":"iphone17","app_version":"0.1.0","recording_state":{"recording":false}}
{"v":"1.1","type":"hello.ack","id":"1","hub_version":"0.1.0","hub_ns":123456789}
{"v":"1.0","type":"capabilities.report","id":"2","model":"iPhone18,1","lenses":[...],"zoom":{"min":0.5,"max":8,"stops":[0.5,1,2,4,8]},"formats":[...],"locks":["focus","exposure","white_balance"],"audio_inputs":[...],"device_clock":"host_time","timestamp_source":"capture_session_clock"}
```

## Example recording

```json
{"v":"1.1","type":"camera.configure","id":"c1","width":3840,"height":2160,"fps":30,"codec":"hevc"}
{"v":"1.0","type":"reply","id":"c1","ok":true}
{"v":"1.1","type":"record.start","id":"c2","session_id":"20261128-140322","segment_index":1,"filename":"test-shot_iphone17_01.mov"}
{"v":"1.0","type":"part.started","id":"e1","session_id":"20261128-140322","segment_index":1,"part":1,"filename":"test-shot_iphone17_01.mov","start_device_ns":912345678901}
{"v":"1.0","type":"reply","id":"c2","ok":true}
{"v":"1.1","type":"record.stop","id":"c3","session_id":"20261128-140322"}
{"v":"1.0","type":"part.ended","id":"e2","session_id":"20261128-140322","segment_index":1,"part":1,"filename":"test-shot_iphone17_01.mov","end_device_ns":922345678901,"bytes":61234567}
{"v":"1.0","type":"reply","id":"c3","ok":true}
```
