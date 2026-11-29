# Spielberg hub

The hub daemon: one Python process that phones connect to (WebSocket `/node` on the LAN port)
and the cameraman agent drives (MCP over Streamable HTTP on `127.0.0.1`). It advertises
itself over mDNS as `_spielberg._tcp`. The wire contract lives in [`../protocol/`](../protocol/).

Layout: `spielberg/core/` is the pure core (registry, event log, session state machine and
session model in `session.py`, snapshot requests in `snapshots.py`, monitor preview frames and leases in `preview.py`; no I/O), `spielberg/adapters/` holds everything that touches the outside world, `spielberg/app.py`
wires them together.

## Run it in the foreground

```sh
cd hub
uv run spielberg-hub            # Ctrl-C stops it cleanly
```

On first start it writes `~/.config/spielberg/hub.toml` with the defaults:

| Key | Default | Meaning |
| --- | --- | --- |
| `node_port` | `8765` | LAN port for phones (`ws://<hub>:8765/node`, `PUT /snapshots/{id}`, `PUT /preview/{node_id}`, `HEAD`/`PUT /sessions/{id}/files/{name}` clip uploads) |
| `mcp_port` | `8766` | MCP for the agent: `http://127.0.0.1:8766/mcp` (loopback only, by design) |
| `monitor_port` | `8767` | Your monitor page: `http://127.0.0.1:8767` (loopback only) |
| `preview_client_window_s`, `preview_renew_s` | `5`, `3` | Optional (not in the generated file): how long after its last poll the monitor page counts as open, and how often `preview.start` is renewed |
| `default_session_dir` | `~/Videos/spielberg` | Where keypad-started sessions go (and `create_session` without a folder) |
| `command_timeout_s` | `10` | How long the hub waits for a phone to answer a command before `DEVICE_OFFLINE`; a keypad press waiting longer than this for a running agent call logs `keypad.waiting` |
| `heartbeat_s`, `offline_after_s` | `5`, `15` | Phone link heartbeat (Story 4.2): the hub pings each phone every `heartbeat_s` and drops one that hasn't answered within `offline_after_s` (must be larger), so a phone that fell off Wi-Fi is offline within 15 s instead of hanging "connected". |
| `snapshot_timeout_s` | `5` | How long `get_snapshot` waits for the phone's JPEG upload before `DEVICE_OFFLINE` "snapshot timed out" |
| `auto_collect` | `true` | After `end_session`, collect every clip into the session folder by itself (`ended -> collecting -> done`); `false` waits for `collect_files` |
| `default_fps` | `25` | Frame rate `create_session` asks every camera for (25 suits 50 Hz mains: no light flicker); a camera without it records at its closest rate |
| `stall_after_s` | `120` | A connected camera with clips still to collect that uploads nothing for this long logs `collect.stalled` once (Story 4.5), e.g. the iPhone app went to the background |

Logs are JSON lines on stdout. Flags: `--config PATH`, `--no-mdns`.

## Try it with the fake node

In a second terminal:

```sh
cd hub
uv run python tools/fake_node.py              # hello -> hello.ack -> capabilities, stays connected
uv run python tools/fake_node.py --discover   # same, but finds the hub via mDNS
uv run python tools/fake_node.py --bad-major  # expect error UNSUPPORTED, socket closed
uv run python tools/fake_node.py --bad-frame  # expect error UNSUPPORTED, socket closed
```

Check discovery (needs `sudo apt install avahi-utils` for `avahi-browse`):

```sh
avahi-browse -rt _spielberg._tcp     # lists "spielberg-hub on <host>", port 8765, txt "v=1"
```

Point an MCP client at `http://127.0.0.1:8766/mcp`, for example in Claude Code:

```sh
claude mcp add --transport http spielberg http://127.0.0.1:8766/mcp
```

## Monitor page

Open `http://127.0.0.1:8767` in a browser on the hub machine (Story 1.8). It is read-only except stop
confirmation (below): it never starts, stops or configures anything else. The header shows the session id, its state (or "no
session"), the elapsed time, the last 5 markers (time into the session + text) and the free disk
space where the session folder lives. Each camera that ever connected gets a tile:

- a live preview (about 480 px at 2 fps). The label in its corner says `live` while the phone is
  previewing and the frame is fresh, `N.N s` (the frame's age) when it isn't previewing,
  `frame N s old` in amber once the frame is 3 s old or more, `waiting for preview` before the
  first frame, and `preview unavailable: <reason>` in amber when the phone refused or didn't
  answer `preview.start` (the hub then asks again after 30 s, then every 60 s, and at once after
  a reconnect);
- **● REC** with the clip and a mm:ss timer while it records (`● REC shoot_iphone17_03 · 00:42`
  on the preview, the file in the clip row), or "idle"; below it `session 12:34 total` while a
  session is armed, recording or paused, so every new clip after a resume is clearly the same shoot;
- format (`3840×2160 · 25 fps · HEVC`), zoom (`2.5×`) and the AF-L / AE-L / AWB-L lock badges;
- upload progress (files and bytes) while its clips are collecting;
- health: battery % (⚡ while charging), free storage, and heat (`normal`, `fair`, `serious`, `critical`)
  (hover for the report's age and the mic route), plus an amber badge per warning in force
  (`storage low`, `battery low`, `app expiring`). The tile border turns amber while a warning is
  in force or the heat is serious/critical. The header's
  hub disk turns amber with `· LOW` while the hub disk warning holds;
- offline cameras are greyed out with their last frame dimmed.

After the cameras comes a **screen** tile (no preview): `screen on` / `screen off` (knob press),
**● REC** with `screen_<NN>.mp4` and a timer while it records, fps and codec from `[screen]`,
and `unavailable: <reason>` (greyed) when the hub has no screen recorder. The header also shows
`keypad connected` / `keypad disconnected` (hover for the detail, e.g. the missing udev rule),
and the state badge reads `paused` after a keypad pause.

Below the tiles, the **session log** shows the latest 30 lines of the latest session's
`timeline.txt` (see "Session folder"), newest at the bottom, following new lines unless you
scrolled up.

**Stop confirmation (the page's only control).** A stop press (key 3) doesn't end the shoot at
once: it opens a large red "End the shoot? Press STOP again or click Confirm — N s" modal with
**Confirm** and **Cancel** and a countdown of `stop_confirm_s` (default 5). Confirm (or key 3
again) ends the session; Cancel, the countdown running out, or key 1 / key 2 (which then only
cancel, their own action is not applied) keep shooting. The page does this with
`POST /api/confirm-stop` / `POST /api/cancel-stop`; both need `Content-Type: application/json`
or `X-Spielberg: 1` (403 otherwise, so a cross-site form can't post them) and answer 409 when no
stop is pending. `/api/monitor` has `stop_pending: {session_id, deadline_hub_ns, seconds_left}`
or `null`, and `timeline` (the log lines). The agent's `end_session` never asks.

The page polls `GET /api/monitor` (JSON) every 500 ms and loads `GET /frame/{node_id}.jpg?seq=N`
when a newer frame exists. If a poll fails or takes over 2 s, the tiles dim under a "stale"
banner and the REC timers freeze (greyed) until the hub answers again. Polling `/api/monitor`
is what keeps the phones previewing (any client polling it counts as an open page): while some
client polled within the last 5 s (`preview_client_window_s`), the hub sends each connected phone `preview.start {max_width: 480, fps: 2,
ttl_s: 10}` and renews it every 3 s (`preview_renew_s`); the phone pushes JPEGs to
`PUT /preview/{node_id}` on the node port (accepted only under a lease and from the phone's own
host). After the last poll the hub sends `preview.stop`, and a phone also stops by itself
when the ttl lapses (page closed, hub gone). Only the latest frame per camera is kept, in memory;
nothing is written to disk. The listener is bound to `127.0.0.1` and refuses other `Host` names.
With the fake node (`tools/fake_node.py`) the tile shows its tiny grey 16×9 frame.

## MCP tools

| Tool | What it does |
| --- | --- |
| `list_devices()` | Every phone that ever connected, with its capability report and current settings |
| `get_events(since_seq)` | Events after `since_seq`, in order (the guaranteed delivery path) |
| `create_session(folder=None, planned_duration_s=14400)` | Makes `<folder>/<session_id>/` (absolute folder, default `default_session_dir`; `session_id` = local `YYYYMMDD-HHMMSS`, `-2`, `-3` if taken), sends every connected camera `camera.configure` (4K HEVC at `default_fps`, 25 by default, or its best format at that rate or the closest one), writes `manifest.json` + `clips.csv`. State `armed` |
| `start_recording(name, devices=None, duration_s=None)` | Starts a named clip on those labels (`None` = every connected camera; `[]` is refused). A camera already recording gets `INVALID_STATE`. Each camera records `<name>_<label>_<NN>.mov`. With `duration_s` the hub stops them by itself (event `record.auto_stop`, retried with backoff up to every 5 s if the stop fails); a manual stop first cancels that. The first call moves the session to `recording`. `USER_PAUSED` while Kamal has paused from the keypad |
| `stop_recording(devices=None)` | Stops those cameras. The session stays `recording` with an empty live set, so markers still work. While `paused` it takes those cameras out of the set the keypad resume restarts. With no session recording, `stop_recording([label])` stops a phone that reported an orphan recording (event `node.orphan_recording`) |
| `add_marker(text)` | `{text, hub_ns}`, only while `recording` or `paused` |
| `end_session()` | Stops every live camera and the screen, then `ended` (also from `paused`). From `armed` it cancels the session: nothing was recorded, so it goes straight to `done` (history `armed, ended, done`), with or without `auto_collect`. Otherwise, with `auto_collect` it then moves to `collecting` and sends each camera `collect.request` for its clips (result `collect: [{device, ok, files} \| {device, error, files}]`); the session is `done` when every clip is in the folder, verified |
| `collect_files(session_id=None)` | Re-sends `collect.request` for the clips of that session (default: the latest) that aren't collected yet; starts the collection of an `ended` session. Returns `{session_id, state, pending: [{device, filename, failed?}], collected, stalled, requests}`; `failed` is the last reason (`missing on the phone`, `sha256 mismatch ...`, `copy in the folder is larger than the clip ...`); `stalled` lists cameras whose collection is stuck (Story 4.5). `INVALID_STATE` while the session is open, `UNSUPPORTED` for an unknown id |
| `configure_camera(device, lens=None, zoom=None, zoom_duration_s=1.0, focus_lock=None, exposure_lock=None, white_balance_lock=None, width=None, height=None, fps=None, codec=None)` | Lens, zoom, locks and/or format on one camera; only the fields given change. `lens` is a lens id from the report (= zoom to its `zoom_factor`); `zoom` is in user units (0.5 = ultra-wide, 1 = wide); lens or zoom, not both. `zoom_duration_s` is how long the move takes (0 = instant, max 30). Locks: `true` locks, `false` = continuous auto. The format is all four fields or none. Checked against the report first (`UNSUPPORTED`, nothing sent); a format change while that camera records is `INVALID_STATE`. Lens, zoom and locks work mid-recording. Returns `{device, ok, applied}` and records the change in the manifest's `settings_changes` (with a session) and as event `settings.changed` |
| `get_snapshot(device, max_width=640, quality=0.7)` | One low-res JPEG of what that camera sees (the clip's orientation and zoom), idle or recording, without disturbing the clip. `max_width` 160-1920, `quality` 0.3-0.95. Returns MCP image content (`image/jpeg`) plus text JSON `{device, width, height, bytes, hub_ns, zoom, settings}`; `zoom` is the commanded zoom (during a ramp the frame may lag). Kept in memory only (latest per device, cleared on disconnect), never written to disk; events `snapshot.taken` (no image data) and `snapshot.failed` (`reason`: `timeout`, `refused`, `disconnected`, `rejected_upload` with `status`). Errors: `DEVICE_OFFLINE` (unknown/offline device, a disconnect while waiting, or no upload within `snapshot_timeout_s`: "snapshot timed out"), `UNSUPPORTED` (bad argument), `INVALID_STATE` (the phone's camera isn't ready) |
| `get_status()` | Session state, live set, segment, `user_hold`, `resume_live` and `pending_restart` (keypad pause/resume), `manifest_error`, `pending_files` / `collected_files`, `stalled` (cameras whose collection is stuck, Story 4.5), older sessions still `collecting` (each with `stalled` too), and each device's connection, current clip, settings (format, zoom, locks) and `last_snapshot` `{hub_ns, width, height}` (or null). `screen`: `{label: "screen", state: unavailable\|idle\|recording\|error, available, reason, screen_on, recording: {clip, file, start_hub_ns} \| null, error, codec, container, fps, audio, part_max_s}` (`reason` says why it is unavailable). `keypad`: `{connected, detail, hub_ns}`. Health (Story 4.1): each device's `health` `{battery_pct, charging, free_bytes, thermal_state, audio_route, signing_expires_at, age_s, warnings: [codes]}` (raw values from its latest `health.report`, null = unknown), `hub_disk` `{path, free_bytes, need_bytes, age_s, error, warnings}`, `warnings` `[{code, device, message}]` in force, `session.remaining_s` |

Session calls queue on one lock (they never interleave or fail for being busy), and the
per-device commands inside a call run concurrently. A camera that ends its clip by itself
(interruption, backgrounding) leaves the live set. Multi-device calls return one result per device: `{device, ok, file?}` or `{device, error}`. An
unknown or offline label is `DEVICE_OFFLINE`; a node's own refusal is passed through; no answer
within `command_timeout_s` is `DEVICE_OFFLINE`. Calls in the wrong state fail with
`INVALID_STATE`; a bad argument (an empty name after sanitising, `duration_s` < 1) with
`UNSUPPORTED`. A failing tool returns `is_error` with the text
`Error executing tool <name>: {"code": ..., "message": ...}`.

Timing is the hub's clock only: a clip starts and ends when the phone's `part.started` /
`part.ended` reaches the hub. `clips.csv` lists `name,camera,file,start_wall,end_wall,
duration_s,start_hub_ns,end_hub_ns,collected` per clip, ready for the editor.

Session folder: `manifest.json` (the machine-readable record; `state_history` entries carry
`actor`: keypad, agent, monitor or hub), `clips.csv`, **`timeline.txt`**, `session-state.json`
(what a restart needs, see "Restart recovery") and the clip files.
`timeline.txt` is the human-readable log of the shoot, rewritten atomically with the manifest
(and when a phone comes or goes): local `HH:MM:SS`, one line per thing that happened and who
did it, so the clips of one shoot read as one story across pauses:

```
Session 20261128-143514   (folder: /home/kamal/Videos/spielberg/20261128-143514, created 14:35:14)
14:35:14  ▶ started             by keypad (start key)
14:35:15  ● iphone17 recording  shoot_iphone17_01.mov
14:35:40  ⏸ paused              by keypad (pause key)   (iphone17 stopped: shoot_iphone17_01.mov, 25.1 s)
14:35:52  ▶ resumed             by keypad (pause key)   (restarted iphone17)
14:36:01  ◆ marker              "nice take"  by agent
14:36:30  ⚠ stop requested — waiting for confirmation (keypad)
14:36:31  ■ ended               by keypad (stop key, confirmed)   (iphone17 stopped: shoot_iphone17_02.mov, 39.0 s)
14:36:48  ⬆ collected 2/2 clips — done
```

Lines: ▷ armed / ▶ started, resumed, restarted · ● clip start · ○ clip stop (folded into a
pause or end line when that stopped it) · ▣ screen on/off/recording/stopped · ⏸ paused ·
◆ marker · ⚙ settings (zoom, lens, locks, format; by agent, phone or hub) · ◎ snapshot ·
⚠ offline, stop requested, verify/upload failures · ✓ online · ↩ stop cancelled · ■ ended ·
⬆ collecting / each file collected / done · ↻ hub restarted · ↺ camera back after a drop (what the hub did). It is generated from the session's events
(`core/timeline.py`), so it never disagrees with them.

Collection (Story 1.7, `protocol/http.md`): each phone uploads its clips with `HEAD` (committed
bytes) and chunked `PUT` with `Content-Range` into `<filename>.part` (fsynced per chunk), then
sends `file.complete {bytes, sha256}`. The hub checks size and hash, renames the file into place
and marks the part `collected: true, sha256, collected_wall` (event `file.collected`); a mismatch
moves the `.part` aside to `<file>.mismatch` (never deleted; `file.verify_failed {kept}`) and the
next request starts from 0. With
`auto_collect`, a `file.failed` or `file.verify_failed` file is requested again after 10, 30 and
60 s (event `collect.retry`); after that `collect_files` is the retry. A `file.complete` whose
`bytes` differ from the clip's `part.ended` logs `file.size_mismatch` (the upload is still
verified on its own). Verification runs off the event loop. A late part of a `done` session
moves it back to `collecting` and is requested; a late `part.ended` never overwrites the
verified size (`part.after_collected`). The
folder ends flat: `manifest.json`, `clips.csv`, `timeline.txt` and the clips. A phone offline at the end stays
pending and is asked again when it reconnects. Finished sessions are kept by `session_id` in
memory, so a new session can be created while an old one still collects, and late part or file
events land in their own session. After a hub restart unfinished sessions are reloaded from
their folders (Story 4.3, below), so their uploads resume where they stopped. The hub never
deletes a verified file; the phone never deletes its copy.

USB copies (Story 4.5): 40-50 GB per phone is slow over Wi-Fi, so you may copy clips into the
session folder by hand (from the Mac/Finder, Files app or the local camera folder) **under the
exact file name the hub gave them** (`<name>_<label>_<NN>.mov`, as listed in `manifest.json`),
straight into the session folder, before or while it is `collecting`. Copy, then it's picked up:
a file changed in the last 10 s counts as still copying and is left alone (the `HEAD` answers 0
for now). At the phone's next `HEAD` after that the hub adopts the copy as the upload's committed
bytes (renames it to `.part`, event `file.adopted {filename, bytes, expected_bytes}`): a full
copy needs no upload, a partial one (an interrupted copy) is completed from its size, and either
way the phone's `file.complete` sha256 is checked as for any upload (`file.collected` with
`via: usb`). A copy that fails the check is moved aside to `<file>.mismatch` (never deleted;
`file.verify_failed {kept}`) and the hub asks the camera for that file again at once, from 0. A
copy larger than the clip is moved aside at the `HEAD` (`collect_files` then shows `failed: "copy
in the folder is larger than the clip (...)"`) and the upload simply starts from 0. Then run
`collect_files` (or let `auto_collect` ask) with the phone's app in the foreground.

Stalls: a connected camera with files it was asked for (not failed ones waiting for a retry or
`collect_files`) and no upload activity (HEAD, chunk, collected file) for `stall_after_s` logs
one `collect.stalled {session_id, device, pending, since_s}` and is listed in `get_status`
`session.stalled` / `collecting[].stalled` (and in `collect_files`' result as `stalled`);
`collect.resumed {session_id, device, stalled_s}` when bytes move again. Going offline or
reconnecting resets it. The check runs every `[health] check_interval_s` (60 s), so it fires
up to that long after `stall_after_s`. Usually the iPhone app is in the background: bring it to the front. A
phone hashing a huge adopted copy before its `file.complete` may also show as stalled for a while.

Try a whole session against a running hub (with the phone or the fake node connected):

```sh
uv run python tools/session_demo.py --name test-shot                 # 10 s clip, marker, prints manifest + clips.csv
uv run python tools/session_demo.py --name test-shot --duration 5    # the hub stops it after 5 s
uv run python tools/session_demo.py --name collect-test              # waits for done, lists the folder, sha256 + ffprobe per clip
```

After `end_session` the demo waits for the session to be `done` (`--collect-timeout`, default
600 s; then it calls `collect_files` once and reports what is pending), prints the manifest,
`clips.csv` and the folder listing, checks each clip's sha256 against the manifest and runs
`ffprobe` on it if installed.

Reframe a camera mid-recording (Story 1.5): telephoto, wide, zoom 2.5, lock focus, then a
1080p request that must return `INVALID_STATE`; prints the manifest's `settings_changes` and
checks the clip stayed one file:

```sh
uv run python tools/camera_demo.py                     # --device iphone17 by default
```

Zoom changes made on the phone itself (zoom-stop taps, pinch) arrive as `settings.changed`
with `source: "local"` and land in `settings_changes` too.

Check framing with snapshots (Story 1.6): one idle, then three during a 10 s clip (one after a
zoom to 2x); saves the JPEGs and checks the clip stayed one continuous file:

```sh
uv run python tools/snapshot_demo.py                   # --device iphone17, JPEGs into ./snapshots
uv run python tools/snapshot_demo.py --device fake17 --out /tmp/snaps
```

The fake node answers commands like a phone: `--refuse record.start` makes it reply with an
error, `--silent record.start` makes it never answer (the hub times out). It answers
`snapshot.request` with a tiny 16x9 JPEG; `--silent snapshot.upload` replies but never uploads.
A `preview.start` makes it push that JPEG to `PUT /preview/{node_id}` at the requested fps until
the ttl lapses or a `preview.stop` arrives.
Each `record.start` creates a fake clip of random bytes (`--clip-bytes`), and a `collect.request`
uploads it like the phone (HEAD, `--chunk-bytes` PUTs, `file.complete`, pausing while recording);
`--bad-hash N` reports a wrong sha256 for the first N uploads, `--stop-upload-after CHUNKS`
interrupts the first upload, `--missing` answers every file with `file.failed`.

## Python venv: system `gi` for the screen recorder

GStreamer and Gio come from the system PyGObject (`python3-gi`, `gir1.2-gstreamer-1.0`), which
pip can't install. The hub's uv venv therefore sees system site-packages. This is how the venv
was made (do the same once in the main checkout; an existing `.venv` without the flag must be
recreated):

```sh
cd hub
rm -rf .venv
env -u PYTHONPATH uv venv --system-site-packages --python /usr/bin/python3.12
env -u PYTHONPATH uv sync          # keeps include-system-site-packages = true in .venv/pyvenv.cfg
```

(An existing venv can also be switched in place: set `include-system-site-packages = true` in
`.venv/pyvenv.cfg`, then `env -u PYTHONPATH uv sync`. That is how the main checkout's venv was
switched, without deleting it under a running hub.) Check with
`env -u PYTHONPATH uv run python -c "import gi"`.

Always run with `env -u PYTHONPATH` so the ROS paths from `/opt/ros` don't leak in. Packages
in the venv still win over system ones. Only `spielberg/adapters/screen/recorder.py` imports
`gi`; the rest of the hub and the tests run without it (the gi test is skipped if it's missing,
and the hub then reports the screen unavailable).
System packages the recorder uses: `gstreamer1.0-pipewire` (`pipewiresrc`),
`gstreamer1.0-plugins-bad` (`vah264enc`/`vah265enc`/`vapostproc`), `gstreamer1.0-libav`
(`avenc_aac`), `gstreamer1.0-pulseaudio` (`pulsesrc`).

## Keypad (Stories 2.1, 2.2)

The pad is the CH57x macro pad with **3 keys and 1 clickable knob** (LED backlight), USB
`1189:8890`. It exposes three event nodes (two keyboard, one mouse); the hub grabs **all** of
them exclusively with python-evdev, so no keystroke reaches the focused app.

| On the pad | Sends | Reported button | Meaning |
| --- | --- | --- | --- |
| key 1 | F13 | `primary` | `start`: start (resume when paused) |
| key 2 | F14 | `key2` | `pause`: pause / resume |
| key 3 | F15 | `key3` | `end`: stop, after a confirmation |
| knob press, once | F16 | `knob_press` | `screen`: screen recording on / off (emitted after the 700 ms double-press window) |
| knob press, twice within 700 ms | F16 F16 | `end` | `none`: logged only |
| knob turn left / right | F17 / F18 | `knob_left` / `knob_right` | `none`: logged only; detents < 150 ms apart arrive as one event with `count` |

Every button's meaning comes from `[keypad.actions]` in `hub.toml`: one of `start`, `pause`,
`end`, `screen`, `marker` (a marker `keypad`; unused by default) or `none`. A table there
overrides only the buttons it lists. `[keypad] stop_confirm_s = 5` is the stop confirmation
window (0: a stop press ends at once).

Only key-downs count (key-up and autorepeat are ignored). Each press is
`KeyPress(button, hub_ns, count)`; the pad appearing or disappearing is
`KeypadConnection(connected, hub_ns, detail)`. The device is polled every second, so an unplug
and replug is re-grabbed automatically.

The hub grabs the pad when it starts. If the pad is missing or unreadable, the hub runs anyway
and `get_status` / the monitor show `keypad disconnected` (with the reason). What each press
does (AD-2; the keypad always wins over the agent):

- **start (key 1):** with no open session it creates one in `default_session_dir`, makes every
  connected camera live and records clip `shoot` (`shoot_iphone17_01.mov`; with no camera the
  session still starts). In `armed` it starts every connected camera (name `shoot`). In
  `paused` it resumes (as below); in `recording` it is ignored (`ignored: already recording`).
- **pause (key 2):** in `recording` it **pauses**: every live clip and the screen stop, the
  session is `paused` with `user_hold`, and the agent's `start_recording` gets `USER_PAUSED`.
  In `paused` it **resumes**:
  a new segment, the cameras live before the pause restart with their last clip name
  (`shoot_iphone17_02.mov`) and what was left of a `duration_s` auto-stop, and the screen
  restarts if it is on. A camera whose stop failed at the pause may still be recording (AD-13):
  it is left alone, reported as `not_stopped` in `session.paused`, and not restarted. A camera
  offline at the pause (Wi-Fi drop) is also `not_stopped`, but stays in the resume set: it gets
  its `record.stop` when it reconnects (see "Wi-Fi drop"). A camera
  offline at the resume goes into `pending_restart` and is restarted when it reconnects while
  the session still records (event `session.restarted`).
- **The phones see it too:** every connected phone gets `session.status {session_id, state,
  user_hold}` whenever the latest session's state or `user_hold` changes, and once after its
  handshake (protocol/README.md). It is fire-and-forget (a background task, 3 s cap, failures
  logged at debug only), so it never holds up a press. The iPhone shows `⏸ PAUSED · <session_id>`
  in amber while paused, `● ARMED` when armed, `⬆ collecting` while collecting.
- **stop (key 3):** from `armed`, `recording` or `paused` the first press only asks
  (`keypad.stop_requested`, the monitor's stop modal). A second stop press or the monitor's
  Confirm within `stop_confirm_s` ends the session exactly like `end_session` (then collecting
  -> done; `keypad.stop_confirmed {by: keypad|monitor}`). The window running out, a start /
  pause press (which then does nothing else) or the monitor's Cancel drop it
  (`keypad.stop_cancelled {reason}`). With no open session: logged only.
- **screen (knob press):** toggles `screen_on`. While recording the screen starts / stops at
  once; otherwise it applies at the next start or resume.
- **marker** (not mapped by default): a marker `keypad` while `recording` or `paused`.
- the knob double press (`end`) and turns, and `"none"`: logged only.

Every press is its own event: `keypad.primary`, `keypad.end`, `keypad.key2`, `keypad.key3`,
`keypad.knob_press`, `keypad.knob_left`, `keypad.knob_right`, each with `count`, `press_hub_ns`
and `action` (`start`, `pause`, `resume`, `end`, `stop requested`, `stop cancelled`,
`screen on`, `screen off`, `marker`, or `ignored: <reason>`). Also logged: `keypad.connected` / `keypad.disconnected`,
`session.paused` / `session.resumed`, `screen.on` / `screen.off`, `screen.started` /
`screen.stopped` (with the filename) and `screen.failed`. The per-camera results of a pause or
resume are in `session.paused` / `session.resumed`; the press's `keypad.<button>` event points to it
with `event_seq`. A press goes ahead of every agent call that is waiting for the session lock:
it waits only for the call running now, and is never dropped. If that wait passes
`command_timeout_s`, `keypad.waiting` is logged (the press still runs afterwards).

### 1. Program the pad (once)

Install [`ch57x-keyboard-tool`](https://github.com/kriomant/ch57x-keyboard-tool) (prebuilt
release or `cargo install ch57x-keyboard-tool`), plug the pad in by USB, then:

```sh
ch57x-keyboard-tool validate spielberg/adapters/keypad/ch57x-config.yaml
ch57x-keyboard-tool upload   spielberg/adapters/keypad/ch57x-config.yaml
ch57x-keyboard-tool led 1     # LED: mode 1, fixed ("steady on"); try another number if it isn't calm
```

The pad's EEPROM wears out with writes, so upload once. Without the udev rule below the tool
needs `sudo`.

### 2. Install the udev rule (once)

You're not in the `input` group, so reading the pad needs a rule that gives the logged-in user
access (`TAG+="uaccess"`) to its input nodes, plus its hidraw and USB nodes for the tool:

```sh
hub/setup/install-udev.sh        # prints hub/udev/70-spielberg-keypad.rules, installs it with sudo
```

Then unplug and replug the pad.

### 3. Try it

```sh
env -u PYTHONPATH uv run python tools/keypad_probe.py
```

It prints the matching nodes, then one JSON line per press (`{"event": "press", "button":
"primary", "hub_ns": ..., "count": 1}`) and `connected` / `disconnected` on replug. Press each
key and the knob: nothing must type into the focused window. Without the rule it prints a
`disconnected` event naming the udev rule.

`hub.toml` (all optional; defaults shown in the generated file):

```toml
[keypad]
vid = "1189"
pid = "8890"
knob_debounce_s = 0.15
double_press_ms = 700
[keypad.map]          # evdev key name -> button
KEY_F13 = "primary"
KEY_F14 = "key2"
KEY_F15 = "key3"
KEY_F16 = "knob_press"
KEY_F17 = "knob_left"
KEY_F18 = "knob_right"
[keypad.actions]      # key2, key3, knob_press, knob_left, knob_right -> "screen", "marker" or "none"
key2 = "screen"
key3 = "marker"
```

## Screen recorder (Story 2.3)

Records the primary monitor with no dialog through the Mutter ScreenCast D-Bus API
(`CreateSession` → `RecordMonitor("", cursor embedded)` → `Start` → `PipeWireStreamAdded`), into
`pipewiresrc` → `videorate` (constant `[screen] fps`, default 25; `keepalive-time` repeats frames on a static
screen) → `vapostproc` → `vah264enc` (or `vah265enc`) → `splitmuxsink`, with the default
PulseAudio/PipeWire source (`pulsesrc` → `avenc_aac`, or `opusenc` for mkv) in the same file.
Files are `<basename>.mp4`, then `<basename>_p2.mp4`, `_p3`, ... split every `part_max_s`
(default 600 s).

In a session the screen is the keypad-only pseudo-device `screen`: it records while the session
is `recording` and the knob press (screen action) has turned `screen_on` on. Each run is one clip `screen_<NN>.mp4` (NN
counts per session; a pause and resume gives `screen_01.mp4`, `screen_02.mp4`), written straight
into the session folder. Its parts go into the manifest and `clips.csv` (camera `screen`) with
the recorder's hub times and sizes, already `collected` (no sha256, no upload). If the recorder
fails, `screen.failed` is logged, `get_status` shows `screen.state: "error"` with the message,
and `screen_on` stays set (the next start or resume tries again). Without `gi` the hub runs
without it and reports `screen.state: "unavailable"`. When the hub stops it closes a running
screen clip cleanly.

The pipeline runs on the system monotonic clock with a base time the adapter sets itself, so
each part's start and end are `base_time + running time` = hub `CLOCK_MONOTONIC` ns, the same
timebase as everything else (AD-7). It needs the graphical session's D-Bus (run from your
desktop session or the user service).

```sh
env -u PYTHONPATH uv run python tools/screen_probe.py --seconds 20 --out /tmp/x            # one part
env -u PYTHONPATH uv run python tools/screen_probe.py --seconds 20 --part-max 8 --out /tmp/x  # three parts
```

It prints each part (index, file, base time, start/end hub ns, gap to the previous part) and
its `ffprobe` result (resolution, frame rates, frame count, audio track). Expect 3840x2160 h264
at `25/1`, about 47 Mbit/s at the encoder's default rate control.

`hub.toml`: `[screen] part_max_s = 600`, `codec = "h264"` (or `"h265"`), `container = "mp4"` (or
`"mkv"`), `audio = true`, `fps = 25`. There is no MCP tool for the screen (AD-2: keypad only).

If Mutter answers `Session creation inhibited`, something (a locked screen, or another
screen-sharing session) is blocking screen casts; unlock / stop sharing and try again.

## Health and warnings (Story 4.1)

Every camera sends raw `health.report` values (protocol 1.3): the iPhones battery, charging, free
storage, thermal state, mic route and signing expiry; the local cameras only the free bytes of the
hub disk they record to. The core alone judges them (AD-11), and only while a session is open
(armed, recording, paused). Without a session the values are shown and nothing is warned.

| Code | Device | When |
| --- | --- | --- |
| `STORAGE_LOW` | a camera | free bytes < its estimated bytes for the remaining planned time × `storage_margin` |
| `STORAGE_LOW` | `hub` | the session disk's free bytes < every session camera's estimate, local cameras counted twice (staging copy + session copy) |
| `BATTERY_LOW` | a camera | battery ≤ `battery_low_pct` and not charging |
| `SIGNING_EXPIRING` | an iPhone | the app's provisioning profile expires before the planned end (unknown expiry: no warning) |

The estimate is width × height × fps × `bits_per_pixel` (0.2: 4K30 ≈ 50 Mbit/s ≈ 0.4 GB a minute);
the remaining time is `planned_duration_s` (from `create_session`, 4 h by default) minus the time
since the session was created, pauses included. The checks run at create, at start, on every
report, on a format change and every `check_interval_s` (when the hub also measures its own disk:
the latest unfinished session's folder, else `default_session_dir`; an unmeasurable disk is logged
and never warns). Warnings are edge-triggered: `health.warning {session_id, code, device, message}`
once when one starts, `health.cleared` once when it stops holding (or when the session ends,
`reason: "session ended"`). A changed mic route (both known) is `health.audio_route {from, to}`; a report that leaves a field
out keeps its last value (explicit null = unknown); an offline camera is not judged (its warnings
clear) but still counts toward the hub disk; a thermal state
entering, moving within or leaving serious/critical is `health.thermal {from, to}`. Nothing is
ever done automatically: heat is report-only, you pause from the keypad.

```toml
[health]                 # all optional, defaults shown
battery_low_pct = 20
bits_per_pixel = 0.2
storage_margin = 1.1
check_interval_s = 60
```

Try it: `uv run python tools/fake_node.py --health '{"battery_pct": 15, "charging": false, "free_bytes": 20000000000}'`,
then `create_session` and look for `health.warning` in `get_events`.

## Wi-Fi drop (Story 4.2)

A phone that loses Wi-Fi keeps recording (AD-13) and queues its part events; the hub never stops
a camera because its link dropped. What happens:

- **Drop:** the heartbeat (`heartbeat_s` / `offline_after_s`, uvicorn's WebSocket ping) closes a
  silent socket within `offline_after_s` (`offline_after_s` must be at least 2 x `heartbeat_s`):
  `node.disconnected`, and when the camera matters to the open session (live, to be resumed,
  pending a restart, or with an open part) `device.offline {code: DEVICE_OFFLINE, message,
  device, node_id, session_id, state, live, last_part}` (`state`: the session's; `live`: whether
  it is in the live set; `last_part`: its open part's file or null). It stays in the live set and
  its part stays open. A socket that hasn't finished its handshake (`hello` and
  `capabilities.report`) within 10 s is closed with `UNSUPPORTED` "no hello" / "no
  capabilities.report" (a fixed constant, `HELLO_TIMEOUT_S` in `adapters/nodes/ws.py`, not a
  hub.toml setting).
- **Back:** on every reconnect the hub reconciles the camera from `hello.recording_state`
  against each session it has something open in, and logs one `node.reconciled {node_id, label,
  session_id, state, action, reason?, closed, recording_state, offline_s}` (`closed`: the files
  whose open part it closed, end estimated; `offline_s`: seconds since the drop, absent on the
  first handshake after a hub restart):

| Session now | Camera reports | Hub does | `action` |
| --- | --- | --- | --- |
| `recording` | recording this session's current segment | nothing: the part stays open, queued `part.*` events land dated by `age_ms` (a `_p2` split stays live) | `kept` |
| `recording`, camera live | not recording | closes the open part at the disconnect time (`part.ended estimated: true, reason: "reconnect"`), restarts it as its next clip (`session.restarted reason: reconnect`; a failed start is retried after 1, 2, 4 s, then `gave_up`) | `restarted` |
| `recording`, resumed while it was away | recording the old (pre-pause) clip | `record.stop` for the old clip, then its next clip | `restarted` |
| `paused` | still recording | `record.stop` (its part ends normally); it stays in `resume_live`, so the keypad resume restarts it | `stopped`, reason `paused` |
| `ended` / `collecting` | still recording | `record.stop`, then collected as usual | `stopped`, reason `ended` |
| `recording`, camera not live (e.g. its `stop_recording` failed while it was away) | recording this session's older clip | `record.stop` | `stopped`, reason `not live` |
| any | not recording, but had an open part | closes it at the disconnect time | `none` (only logged when it closed a part) |
| any | not live, nothing open | nothing (no event) | |

A camera that comes back before the heartbeat noticed (a new handshake supersedes the half-open
socket) counts as a drop at its last frame on the old socket: `device.offline`, then reconciled
the same way. A keypad pause whose `record.stop` goes unanswered (`DEVICE_OFFLINE`, a half-open
link) keeps the camera for the resume, like an offline one. The first handshake after a hub restart follows the 4.3
rules below (the hub lost track, so it never stops a recording then). `timeline.txt` shows
`⚠ iphone17 offline` and `↺ iphone17 back  still recording   (offline 42.0 s)`.

Try it: `uv run python tools/fake_node.py --drop-after 20 --down 30` goes silent 20 s after each
handshake and comes back 30 s later, still "recording". Robustness run (its own in-process hub,
two fake phones, no hardware; it doesn't touch the service):

```bash
uv run python tools/stress_reconnect.py --rounds 20     # drop/reconnect across recording, paused, resumed, ended
```

Each cycle checks `device.offline`, exactly one `node.reconciled` with the action above and the
`record.stop`s sent; at the end every clip must be collected and sha256-verified.

## Restart recovery (Story 4.3)

A hub crash, `kill -9` or restart doesn't end the shoot. Next to each `manifest.json` the core
keeps `session-state.json` (atomic like the manifest): the boot id, live set, clip counters,
last clip names, `resume_live`, `pending_restart`, `user_hold`, the auto-stop deadlines and the
creation time. `$XDG_STATE_HOME/spielberg/open-sessions.json` (default
`~/.local/state/spielberg/`) lists every unfinished session folder, since sessions can live in
any folder; a folder joins it with its first manifest and leaves when the session is `done`.

On start, before the node port takes a hello, the hub reads that index and every listed
folder's manifest, `session-state.json` and `timeline.txt`, and carries each session on:

- **recording / paused / armed / collecting** stay as they were, with `user_hold` and the live
  set. Nothing is restarted while paused (a keypad resume does it, as usual).
- A camera that reconnects still recording its open part (`hello.recording_state` with the same
  session and segment) keeps it: no stop, and its later part events (also a `_p2` split) land in
  the same clip.
- A live camera that reconnects **not** recording (the local cameras always do: they died with
  the hub) gets its open part closed at reconnect time (`part.ended` event with
  `estimated: true, reason: "hub_restart"`) and, while the session records, is restarted as its
  next clip (`shot_webcam_01.mov` -> `shot_webcam_02.mov`, event `session.restarted`, reason
  `hub_restart`). A failed restart is tried again after 1, 2 and 4 s (each try is a
  `session.restarted` with `retry_in_s`); after that the camera is left out of the live set.
- A camera that never comes back stays in the live set, offline. The hub never stops a camera
  because it lost its own state; a `part.started` for a clip named before the restart is never a
  stray. Uploads of a collecting session resume (HEAD answers the committed bytes).
- **A reboot** (a different `/proc/sys/kernel/random/boot_id`): CLOCK_MONOTONIC restarted, so
  the hub can't continue the timing. The session's open parts are closed at its last known
  time, it moves to `ended` (actor `hub`, reason `hub rebooted`) and is collected as usual.
- A folder whose manifest or state file is missing or unreadable is skipped, named in the event
  (and kept in the index if it was an OS error, e.g. a disk not mounted yet; a corrupt one drops
  out). An unreadable index is logged, named in the event, and the hub scans
  `default_session_dir` for unfinished sessions instead. A camera recording the session it had
  open keeps its clip and is never sent `record.start`; an auto-stop deadline holds across the
  restart (a clip whose deadline passed while the hub was down isn't restarted). After the last
  failed restart try, `session.restarted` carries `gave_up: true`.

The first event of the new run is `hub.restarted {reloaded: [session_id], skipped: [{path,
reason}], rebooted: [session_id], boot_id}` (only when there was something to reload). Event
seqs start at the hub's wall-clock milliseconds on every start, but never below the previous
start + 10^9 (`event-seq.json` in the state dir, so a clock stepped back can't reuse them), so they keep increasing across
restarts: an agent's old `get_events(since_seq)` cursor gets the new run's events, starting with
`hub.restarted`. `timeline.txt` keeps its earlier lines and adds `↻ hub restarted`.

Not carried over: a pending keypad stop confirmation, the screen recorder (its open part is
closed at the restart; the screen key turns it on again), health warnings (re-evaluated).

Robustness run with the real cameras (stop the service first; it starts its own hub):

```bash
systemctl --user stop spielberg-hub
uv run python tools/stress_restart.py --rounds 100      # kill -9 + restart mid-recording
```

Each round checks that the session is back in `recording` and every camera records again within
10 s; at the end every clip must be collected, match its sha256 and decode.

## Hub-recorded cameras: USB webcam and IP camera

Cameras plugged into (or networked to) the PC are recorded by the hub itself. Each one joins the
hub as an ordinary camera node over 127.0.0.1 (`spielberg/adapters/local_cams/`), so to the agent
`webcam` and `ipcam` are cameras like `iphone17`: listed, configured, recorded, snapshotted,
previewed on the monitor and collected the same way. Configure them in `hub.toml`:

```toml
[[camera]]
kind = "v4l2"          # USB webcam (MJPEG); recorded as H.264 on the GPU (VA-API)
label = "webcam"
device = "C920"        # /dev/videoN, or part of the V4L2 name
# bitrate_kbps = 12000
# Extra V4L2 controls, applied in order on every start (and again once streaming, since the C920
# resets its manual exposure when the stream starts). Example: a fixed exposure for room lights.
# The C920 streams only 7.8 / 15.6 / 31.2 ms (78 / 156 / 312); 156 is about a 180-degree shutter.
# controls = ["auto_exposure=1", "exposure_time_absolute=156", "gain=65"]
# part_max_s = 3600    # a longer recording goes on in its next part (_p2, _p3 ...); 60-6900

[[camera]]
kind = "onvif"         # IP camera: RTSP H.265 recorded as is, zoom over ONVIF
label = "ipcam"
host = "192.168.118.40"
user = "admin"
password = "..."
```

- **Always-on source, per-clip writer.** Each camera keeps one GStreamer source running (frames
  for snapshots and previews); a clip is a separate appsrc -> qtmux pipeline fed from it, with the
  source's own timestamps rebased to 0. Start/stop never reopens the camera.
- **Self-healing.** A source that errors or delivers no frame for 6 s is rebuilt every 3 s until it
  works (webcam unplugged, IP camera rebooted, RTSP stall). A clip recording across the gap
  continues when frames return. The webcam's 50 Hz anti-flicker, fixed 30 fps capture, zoom and focus lock
  are re-applied on every (re)start.
- **Crash-safe files.** qtmux keeps the index in 2 h of reserved space at the start of the file
  and rewrites it every second, so a clip is playable even if the hub dies. Cost: about 8 MB of
  padding per clip.
- **Long recordings split into parts (Story 4.4).** Because that index covers 2 h, a camera
  splits its recording every `part_max_s` (per `[[camera]]`, default 3600 s, allowed 60-6900 s)
  at the next keyframe: `shot_webcam_01.mov`, `shot_webcam_01_p2.mov`, `_p3` ... (webcam frames
  are all keyframes; the IP camera has one every second). The webcam captures at 30 (the C920 has no 25 fps mode) and delivers ~28 fps; `videorate`
  turns that into a constant 25 or 30 fps (as configured) from its timestamps, so a file is as long as the take. The next
  part's pipeline is built a few seconds early, so the switch loses and doubles no frame, and
  each part is a complete file that starts at 0. The camera sends `part.ended` then `part.started` with `reason: "file_cap"`
  (protocol 1.4); the hub keeps it live, keeps its `duration_s` auto-stop, shows the split in
  `timeline.txt` as `↪ webcam next part`, lists every part of the segment in order in the
  manifest and collects them all. If a split's next part doesn't arrive within 10 s, the hub logs
  `part.split_stalled` and takes the camera out of the live set (not while it is offline); a
  later `part.started` makes it live again with its original `duration_s` deadline. The
  iPhones record MOV with no size cap and don't split. To join the parts into one file:

  ```sh
  printf "file '%s'\n" shot_webcam_01.mov shot_webcam_01_p*.mov > list.txt   # _p2.._p9 in order; list _p10+ by hand
  ffmpeg -f concat -safe 0 -i list.txt -c copy shot_webcam_01_joined.mov
  ```
- **IP camera zoom is timed.** This camera reports no zoom position and drops AbsoluteMove, so the
  hub zooms fully out at start (1x, end stop) and moves for the fraction of the 5 s wide-to-tele
  travel the log-zoom distance needs; 1x and 12x drive into the end stops, which re-zeroes the
  estimate. Approximate in between.
- Clips are kept under `~/.local/share/spielberg/local-cams/<label>/<session_id>/` and uploaded to
  the session folder on collection (a local copy); the hub never deletes them.
- Started from VS Code's snap terminal, GIO would load the snap's modules and GStreamer's RTSP
  source dies with a glibc symbol error; `spielberg-hub` drops those snap variables at start.

Robustness run (all operations through the MCP tools, many times):

```
uv run python tools/stress_cams.py                 # webcam + ipcam, 100 rounds
```

## Run a shoot from the keypad (manual test)

With the hub running (`env -u PYTHONPATH uv run spielberg-hub`), the iPhone connected, the pad
plugged in and the monitor page open (`http://127.0.0.1:8767`):

| Press | Expect |
| --- | --- |
| key 1 (start) | header `recording`; the iPhone tile shows `● REC shoot_iphone17_01 · 00:03` and `session … total`; the session log shows `▶ started by keypad (start key)` |
| knob press | (after 0.7 s) screen tile `screen on`, `● REC screen_01` |
| key 2 (pause) | header `paused`; both REC badges go off; the iPhone shows `⏸ PAUSED · <session_id>`; log `⏸ paused by keypad (pause key) (iphone17 stopped: …)` |
| key 2 (resume) | header `recording`; `shoot_iphone17_02` and `screen_02`; log `▶ resumed … (restarted iphone17)` |
| key 3 (stop) | the red "End the shoot?" modal with a 5 s countdown; nothing stops yet |
| wait 5 s | the modal closes, still recording; log `↩ stop cancelled (timeout)` |
| key 3, then Confirm (or key 3 again) | `collecting` with the iPhone uploading, then `done`; log ends `⬆ collected 2/2 clips — done` |

Then check the folder (`ls ~/Videos/spielberg/<session_id>/`): `manifest.json`, `clips.csv`,
`timeline.txt`, `shoot_iphone17_01.mov`, `shoot_iphone17_02.mov`, `screen_01.mp4`,
`screen_02.mp4`, and `cat timeline.txt`. Every press is in the events (`keypad.primary`,
`keypad.knob_press`, `keypad.key2` ×2, `keypad.key3` ×2-3, `keypad.stop_requested`, …), e.g. with the
agent's `get_events` or in the hub log (`journalctl --user -u spielberg-hub | grep keypad.`).
While paused, an agent `start_recording` must answer `USER_PAUSED`.

## Install as a user service

The unit assumes the repo is at `~/Documents/backyardbotics/spielberg` and uv at
`~/.local/bin/uv`; edit `systemd/spielberg-hub.service` if not.

```sh
mkdir -p ~/.config/systemd/user
ln -sf "$PWD/systemd/spielberg-hub.service" ~/.config/systemd/user/spielberg-hub.service
systemctl --user daemon-reload
systemctl --user enable --now spielberg-hub
journalctl --user -u spielberg-hub -f
```

It starts with your graphical login (`After=graphical-session.target`) and restarts on failure.

**Start/Stop buttons instead of autostart (Kamal's setup, 2026-11-29).** Two app launchers run
the service on demand; the unit stays installed (`linked`) but not enabled, so nothing starts at
login:

```sh
ln -sf "$PWD/desktop/spielberg-start.desktop" ~/.local/share/applications/
ln -sf "$PWD/desktop/spielberg-stop.desktop" ~/.local/share/applications/
systemctl --user disable spielberg-hub    # drops the unit link too: link it again
ln -sf "$PWD/systemd/spielberg-hub.service" ~/.config/systemd/user/ && systemctl --user daemon-reload
```

"Spielberg Start" and "Spielberg Stop" then appear in the GNOME app grid (pin them to the dock);
each shows a notification. Stopping the hub never stops a phone's recording: phones keep
recording and are reconciled on the next start (Stories 4.2, 4.3).

## Open the node port in ufw

Phones reach the hub on `node_port` (TCP) and find it via mDNS (UDP 5353). The MCP port stays
closed to the LAN (it only listens on 127.0.0.1 anyway).

```sh
sudo ufw allow from 192.168.0.0/16 to any port 8765 proto tcp comment 'spielberg nodes'
sudo ufw allow from 192.168.0.0/16 to any port 5353 proto udp comment 'mDNS'
```

Narrow the source range to your home subnet.

## Tests

```sh
env -u PYTHONPATH uv run pytest -q
SPIELBERG_SCREEN_TEST=1 env -u PYTHONPATH uv run pytest -q tests/test_screen_parts.py   # also records 3 s of screen
```

Keypad and screen tests (`test_keypad_mapping.py`, `test_screen_parts.py`) cover key mapping,
key-down and repeat filtering, knob coalescing and double press, replug state, part names and
part timing, and the `[keypad]`/`[screen]` config. The real-pad grab test skips unless the pad is
plugged in and readable; the real recording test only runs with `SPIELBERG_SCREEN_TEST=1`.

Core unit tests (state machine, registry and reconnect, event log, session model with live
set, clip names, markers, wrong-state errors, cancel and auto-stop, configure_camera
validation and settings state, snapshot request bookkeeping (single use, expiry) and upload
checks, collection state and verification with sessions kept by id, the `.part` writer and
verifier, the no-I/O import check) plus integration tests that start the app on free ports: the handshake matrix, and the
session matrix with fake nodes (happy path, unknown device, refusal, timeout, auto-stop,
cancel), configure_camera mid-recording (lens, zoom, lock, refused 1080p, local zoom), and the
snapshot matrix (idle, mid-recording with one clip, offline, timeout + late 404, bad uploads
404/404/415/413, concurrent), and the collection matrix with real HTTP uploads (happy path,
hash mismatch + retry from 0, resume after an interrupted upload, wrong offset 409, unknown
file 404, bad range 400, offline device collected after reconnect, missing on the phone, a new
session recording while the old one collects, `auto_collect = false`),
checking `manifest.json` and `clips.csv` in a temp folder. `pyproject.toml` disables the ROS pytest plugins that
leak in from `/opt/ros` on `PYTHONPATH`.
