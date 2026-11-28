# Spielberg hub

The hub daemon: one Python process that phones connect to (WebSocket `/node` on the LAN port)
and the cameraman agent drives (MCP over Streamable HTTP on `127.0.0.1`). It advertises
itself over mDNS as `_spielberg._tcp`. The wire contract lives in [`../protocol/`](../protocol/).

Layout: `spielberg/core/` is the pure core (registry, event log, session state machine and
session model in `session.py`, snapshot requests in `snapshots.py`; no I/O), `spielberg/adapters/` holds everything that touches the outside world, `spielberg/app.py`
wires them together.

## Run it in the foreground

```sh
cd hub
uv run spielberg-hub            # Ctrl-C stops it cleanly
```

On first start it writes `~/.config/spielberg/hub.toml` with the defaults:

| Key | Default | Meaning |
| --- | --- | --- |
| `node_port` | `8765` | LAN port for phones (`ws://<hub>:8765/node`, `PUT /snapshots/{id}`, `HEAD`/`PUT /sessions/{id}/files/{name}` clip uploads) |
| `mcp_port` | `8766` | MCP for the agent: `http://127.0.0.1:8766/mcp` (loopback only, by design) |
| `default_session_dir` | `~/Videos/spielberg` | Where keypad-started sessions go (later stories) |
| `command_timeout_s` | `10` | How long the hub waits for a phone to answer a command before `DEVICE_OFFLINE` |
| `snapshot_timeout_s` | `5` | How long `get_snapshot` waits for the phone's JPEG upload before `DEVICE_OFFLINE` "snapshot timed out" |
| `auto_collect` | `true` | After `end_session`, collect every clip into the session folder by itself (`ended -> collecting -> done`); `false` waits for `collect_files` |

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

## MCP tools

| Tool | What it does |
| --- | --- |
| `list_devices()` | Every phone that ever connected, with its capability report and current settings |
| `get_events(since_seq)` | Events after `since_seq`, in order (the guaranteed delivery path) |
| `create_session(folder=None, planned_duration_s=14400)` | Makes `<folder>/<session_id>/` (absolute folder, default `default_session_dir`; `session_id` = local `YYYYMMDD-HHMMSS`, `-2`, `-3` if taken), sends every connected camera `camera.configure` (4K/30 HEVC or its best format), writes `manifest.json` + `clips.csv`. State `armed` |
| `start_recording(name, devices=None, duration_s=None)` | Starts a named clip on those labels (`None` = every connected camera; `[]` is refused). A camera already recording gets `INVALID_STATE`. Each camera records `<name>_<label>_<NN>.mov`. With `duration_s` the hub stops them by itself (event `record.auto_stop`, retried with backoff up to every 5 s if the stop fails); a manual stop first cancels that. The first call moves the session to `recording` |
| `stop_recording(devices=None)` | Stops those cameras. The session stays `recording` with an empty live set, so markers still work. With no session recording, `stop_recording([label])` stops a phone that reported an orphan recording (event `node.orphan_recording`) |
| `add_marker(text)` | `{text, hub_ns}`, only while `recording` |
| `end_session()` | Stops every live camera, then `ended`. From `armed` it cancels the session: nothing was recorded, so it goes straight to `done` (history `armed, ended, done`), with or without `auto_collect`. Otherwise, with `auto_collect` it then moves to `collecting` and sends each camera `collect.request` for its clips (result `collect: [{device, ok, files} \| {device, error, files}]`); the session is `done` when every clip is in the folder, verified |
| `collect_files(session_id=None)` | Re-sends `collect.request` for the clips of that session (default: the latest) that aren't collected yet; starts the collection of an `ended` session. Returns `{session_id, state, pending: [{device, filename, failed?}], collected, requests}`; `failed` is the last reason (`missing on the phone`, `sha256 mismatch ...`). `INVALID_STATE` while the session is open, `UNSUPPORTED` for an unknown id |
| `configure_camera(device, lens=None, zoom=None, zoom_duration_s=1.0, focus_lock=None, exposure_lock=None, white_balance_lock=None, width=None, height=None, fps=None, codec=None)` | Lens, zoom, locks and/or format on one camera; only the fields given change. `lens` is a lens id from the report (= zoom to its `zoom_factor`); `zoom` is in user units (0.5 = ultra-wide, 1 = wide); lens or zoom, not both. `zoom_duration_s` is how long the move takes (0 = instant, max 30). Locks: `true` locks, `false` = continuous auto. The format is all four fields or none. Checked against the report first (`UNSUPPORTED`, nothing sent); a format change while that camera records is `INVALID_STATE`. Lens, zoom and locks work mid-recording. Returns `{device, ok, applied}` and records the change in the manifest's `settings_changes` (with a session) and as event `settings.changed` |
| `get_snapshot(device, max_width=640, quality=0.7)` | One low-res JPEG of what that camera sees (the clip's orientation and zoom), idle or recording, without disturbing the clip. `max_width` 160-1920, `quality` 0.3-0.95. Returns MCP image content (`image/jpeg`) plus text JSON `{device, width, height, bytes, hub_ns, zoom, settings}`; `zoom` is the commanded zoom (during a ramp the frame may lag). Kept in memory only (latest per device, cleared on disconnect), never written to disk; events `snapshot.taken` (no image data) and `snapshot.failed` (`reason`: `timeout`, `refused`, `disconnected`, `rejected_upload` with `status`). Errors: `DEVICE_OFFLINE` (unknown/offline device, a disconnect while waiting, or no upload within `snapshot_timeout_s`: "snapshot timed out"), `UNSUPPORTED` (bad argument), `INVALID_STATE` (the phone's camera isn't ready) |
| `get_status()` | Session state, live set, segment, `manifest_error`, `pending_files` / `collected_files`, older sessions still `collecting`, and each device's connection, current clip, settings (format, zoom, locks) and `last_snapshot` `{hub_ns, width, height}` (or null) |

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

Collection (Story 1.7, `protocol/http.md`): each phone uploads its clips with `HEAD` (committed
bytes) and chunked `PUT` with `Content-Range` into `<filename>.part` (fsynced per chunk), then
sends `file.complete {bytes, sha256}`. The hub checks size and hash, renames the file into place
and marks the part `collected: true, sha256, collected_wall` (event `file.collected`); a mismatch
deletes the `.part` and logs `file.verify_failed` (the next request starts from 0). With
`auto_collect`, a `file.failed` or `file.verify_failed` file is requested again after 10, 30 and
60 s (event `collect.retry`); after that `collect_files` is the retry. A `file.complete` whose
`bytes` differ from the clip's `part.ended` logs `file.size_mismatch` (the upload is still
verified on its own). Verification runs off the event loop. A late part of a `done` session
moves it back to `collecting` and is requested; a late `part.ended` never overwrites the
verified size (`part.after_collected`). The
folder ends flat: `manifest.json`, `clips.csv` and the clips. A phone offline at the end stays
pending and is asked again when it reconnects. Finished sessions are kept by `session_id` in
memory, so a new session can be created while an old one still collects, and late part or file
events land in their own session. After a hub restart the old sessions are not reloaded: their
uploads get 404 and need a manual copy (or a re-run) for now. The hub never deletes a verified
file; the phone never deletes its copy.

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
Each `record.start` creates a fake clip of random bytes (`--clip-bytes`), and a `collect.request`
uploads it like the phone (HEAD, `--chunk-bytes` PUTs, `file.complete`, pausing while recording);
`--bad-hash N` reports a wrong sha256 for the first N uploads, `--stop-upload-after CHUNKS`
interrupts the first upload, `--missing` answers every file with `file.failed`.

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
uv run pytest -q
```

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
