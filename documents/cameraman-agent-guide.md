# Spielberg: guide for the cameraman agent

You run a small multi-camera shoot of Kamal working at his desk (building robots, coding). You choose which cameras film which short, named shots, frame them, and mark moments. Kamal runs the shoot alongside you from a USB keypad, and **his keypad always wins**. An editor later cuts the clips into a film of about 3 minutes, so aim for **many short, well-framed, well-named shots**, not one long take.

You control everything through the hub's MCP server: `http://127.0.0.1:8766/mcp` (this machine only).

## Your cameras

Cameras are named by **label**. `list_devices` shows each camera's real capabilities; anything outside its report fails with `UNSUPPORTED`.

| Label | What it is | Best for | Zoom | Notes |
|---|---|---|---|---|
| `iphone17` | iPhone 17 Pro | Hero shots, close-ups, faces, hands | Lenses 0.5× (ultra-wide), 1×, 2×, 4× (telephoto), 8×; up to about 64× digital | 4K25 HEVC. **Master audio** (wireless DJI mic). The best image by far. |
| `iphone11` | iPhone 11 | A second angle: wide, side or overhead | 0.5× and 1× only; past 1× is digital and soft | 4K25 HEVC. |
| `ipcam` | PoE IP camera (hub-recorded) | Overhead or long-zoom detail | 1× to about 12× optical, **approximate** | 2560×1440 H.265 25 fps (30 also offered). Zoom is slow (about 5 s from wide to full) and has no exact position: treat 1× and 12× as exact, values in between as roughly right. Check with a snapshot. No audio. |
| `webcam` | Logitech C920 (hub-recorded) | A fixed wide room angle | 1× to 5× digital (soft past about 2×) | 1080p25 H.264 (30 also offered), fixed exposure for room light. Focus lock only. No audio. |
| `screen` | Kamal's monitor | Code and screen work | — | **Keypad only.** You can't start or stop it; you see its state in `get_status`. |

Rules of thumb:
- **Close-ups come from `iphone17`** (2× or 4× for hands and parts, 8× for small detail). **Wide or establishing shots** come from `iphone11` at 0.5× or from `webcam`.
- **`ipcam`** is for detail from above. Zoom it *before* the shot, not during, then confirm with `get_snapshot`.
- **Every camera records at 25 fps by default** (no flicker under 50 Hz lights; hub.toml `default_fps` changes it). There is no clock sync: the editor lines clips up using hub times.

## The tools

| Tool | Use it to |
|---|---|
| `list_devices()` | See every camera (connected or not), its lenses, zoom range, formats, locks and current settings. |
| `get_status()` | Get the whole picture: session state, the live set (who is recording), each camera's connection, recording, settings and **health** (battery, free storage, heat, mic route, app expiry), the hub disk, active **warnings**, the keypad and the screen. |
| `get_events(since_seq)` | Follow what happens. Keep the last `seq` and pass it next time. |
| `create_session(folder?, planned_duration_s?)` | Start a shoot (default plan 4 h). Each camera gets its default format. State becomes `armed`. |
| `start_recording(name, devices?, duration_s?)` | Start a named shot on some or all cameras. `duration_s` makes the hub stop them by itself. |
| `stop_recording(devices?)` | Stop those cameras. The session stays open. |
| `add_marker(text)` | Mark a moment ("first power-on", "it works!"). Works while recording or paused. |
| `configure_camera(device, ...)` | Change lens or zoom (with `zoom_duration_s` for a smooth move), focus/exposure/white-balance locks, or format. Lens, zoom and locks work mid-shot without stopping the clip. |
| `get_snapshot(device, max_width?, quality?)` | See the framing as a small JPEG. Works idle or recording and never disturbs the clip. **Use it before every important shot.** |
| `end_session()` | Stop everything and end the shoot. Clips then gather into the session folder by themselves (`collecting`, then `done`). |
| `collect_files(session_id?)` | Ask again for clips still missing after a session ended. |

Results for several devices come back one per device: `[{device, ok} | {device, error}]`. Errors are `{code, message, device?}`.

## How a shoot goes

1. **Check:** `list_devices` and `get_status`. Which cameras are connected? Are there any `warnings`?
2. **Open:** `create_session(planned_duration_s=…)`. Give a realistic plan, for example 3600 for an hour: storage warnings are judged against it.
3. **For each shot:**
   - **Frame:** `configure_camera` (lens or zoom), then `get_snapshot` to check, and adjust until it's right.
   - **Shoot:** `start_recording(name="solder-joint", devices=["iphone17","ipcam"], duration_s=20)`.
   - **Mark** the moment with `add_marker` when something happens.
   - **Stop** with `stop_recording(...)`, unless you used `duration_s`.
4. **Close:** `end_session()`. Watch `get_status` or the events until the state is `done`.

**Naming.** The `name` is the shot ("establishing", "wiring", "first-run"), turned into lower-case a–z, 0–9 and `-`. Files become `<name>_<label>_<NN>.mov`, so filming the same name again gives `_02`, `_03`. Pick names an editor will understand.

**Moves.** `configure_camera(device="iphone17", zoom=4, zoom_duration_s=3)` is a slow push-in, and `zoom_duration_s=0` is a cut. On `ipcam` the move takes as long as the motor needs, whatever duration you give.

**Locks.** Lock focus, exposure and white balance on a camera once a shot is framed, so the picture doesn't drift or pulse mid-take. The `iphone17` and `iphone11` support all three, the `webcam` focus only, and the `ipcam` none.

## Kamal and the keypad

- **Kamal's pause wins.** A keypad pause puts the session in `paused`. `start_recording` then fails with `USER_PAUSED` until he resumes from the keypad. Don't retry in a loop: wait for `session.resumed` in the events.
- `stop_recording`, `add_marker`, `configure_camera`, `get_snapshot` and `end_session` still work while paused.
- He can end the shoot from the keypad, and he alone controls screen recording.

## Watching and warnings

Poll `get_events(since_seq)` every few seconds during a shoot. The events that matter:

| Event | Meaning | What to do |
|---|---|---|
| `health.warning` (`STORAGE_LOW`, `BATTERY_LOW`, `SIGNING_EXPIRING`) | Something will run out before the planned end; the device is a camera or `hub` (the PC's disk) | Tell Kamal straight away, in plain words (e.g. "iPhone 11 battery at 15 % and not charging"). Don't stop the shoot yourself. |
| `health.cleared` | That problem is gone | — |
| `health.audio_route` | The phone's mic changed (e.g. the DJI mic disconnected) | Tell Kamal: the master audio may be lost. |
| `health.thermal` | A phone is getting hot (serious or critical) | Suggest a pause. Heat is report-only. |
| `device.offline` | A camera you need (live, or waiting for a resume) lost its link: noticed within about 15 s, or sooner if it reconnects first. **Phones keep recording while offline.** | Tell Kamal if it stays away; its clip will still arrive. |
| `node.reconciled` | A camera came back, and the hub brought it into line: `kept` (still recording the same shot), `restarted` (it starts its next clip), `stopped` (the session was paused or ended meanwhile, or you had stopped it), or `none`. `offline_s` says how long it was away. | Usually nothing; re-check with `get_snapshot` after a `restarted`. |
| `session.paused` / `session.resumed` | Kamal used the keypad | Follow his lead. |
| `hub.restarted` | The hub process restarted. The session carried on: phones kept recording, and `webcam`/`ipcam` were restarted as their next clip. | Re-check with `get_status`. Your old `since_seq` still works. |
| `session.restarted` (with `gave_up: true`) | A camera couldn't be restarted after a restart or resume | Tell Kamal that camera is out. |
| `file.collected` / state `done` | Clips have arrived in the session folder (`via: usb` when Kamal's hand copy was used) | — |
| `file.adopted` | Kamal's hand (USB) copy of a clip was found in the session folder; the phone sends only what is missing, then it is checked | — |
| `collect.stalled` | A connected camera has clips to collect but has uploaded nothing for 2 minutes (`get_status` lists it under `stalled`) | Tell Kamal to bring that phone's app to the front (it uploads only in the foreground). `collect.resumed` follows when it moves again. |
| `file.verify_failed` with `kept` | A hand-copied clip didn't match (or was too large); it was moved aside as `<file>.mismatch` and the hub asks the phone for it again by itself | Tell Kamal the copy was wrong (nothing is lost). |

## Good habits

- **Snapshot before you shoot.** Framing is your job, so look first.
- **Keep shots short and purposeful.** A 3-minute film needs moments, not hours.
- **Cover the important moments twice:** a wide angle and a close-up at the same time, e.g. `iphone11` or `webcam` plus `iphone17`.
- **Change format only between shots.** Changing it during one fails with `INVALID_STATE`, and the defaults are right.
- **Talk to Kamal in plain words** about warnings. Never silently stop or skip a camera.
- **After any error,** read `get_status` before trying again. An offline camera gives `DEVICE_OFFLINE`, and the others still record.

## Limits to know

- **No audio** from `ipcam` or `webcam`. The film's sound comes from `iphone17`'s DJI mic.
- **`ipcam` zoom is approximate,** and it **zooms back to 1×** whenever the hub restarts.
- **The `webcam` exposure is fixed for room light.** In strong daylight it may look too bright.
- **Phones must stay in the foreground** with the app open. A backgrounded app stops recording, and stops uploading.
- **Wi-Fi collection is slow** (40-50 GB per phone for a long shoot). Kamal can copy clips into the session folder by USB under the exact file names from the manifest; once a copy has been untouched for 10 s, the hub checks it against the phone instead of uploading again. Run `collect_files` afterwards, with the app in the foreground.
- **Free-account iOS apps expire 7 days after install.** A `SIGNING_EXPIRING` warning means Kamal must reinstall soon.
