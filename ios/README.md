# Spielberg iOS app

A minimal SwiftUI and AVFoundation camera app, built on Linux with
[xtool](https://github.com/xtool-org/xtool). It records 4K/30 HEVC with AAC
audio and switches between the ultra-wide and wide lens mid-recording without
cutting the file. Since Story 1.3 it also joins the Spielberg hub on the LAN
and reports what its camera can really do. Since Story 1.4 recording is driven
by the hub only: there is no Record button on the phone.

## Build and run

Do the one-time `xtool setup` first (Apple ID login plus the Darwin SDK from
`Xcode.xip`). Then:

```sh
. ~/.local/share/swiftly/env.sh   # put swift on PATH (needed in non-login shells)
cd ios
xtool dev build                   # compile only, no device needed
xtool dev                         # build, sign, install over USB and launch
```

With a free Apple ID the app expires after 7 days. Run `xtool dev` again to
re-sign it. On the very first install, trust the developer profile on the
phone under Settings → General → VPN & Device Management.

## Using it

- **Recording** is started and stopped by the hub (the agent's
  `start_recording` / `stop_recording`). The status above the zoom row shows
  `● REC <clip> mm:ss` in red while recording (for example
  `● REC test-shot_iphone17_01 00:07`), `starting…` / `stopping…` in between.
  When not recording it shows the hub's session state from `session.status`:
  `⏸ PAUSED · <session_id>` in amber after a keypad pause, `● ARMED` when a
  session is armed, `⬆ collecting` while the hub collects clips, and `idle`
  otherwise (also while the link is down: the state is resent after each
  handshake).
- **Zoom stops:** the row of buttons at the bottom has one button per real zoom
  stop the camera reports: the ultra-wide (0.5×), each lens switch-over (1×)
  and, on iOS 18+, each native-resolution sensor crop (for example 2×). Tap one
  to ramp the zoom to that stop. The stop nearest the current zoom is
  highlighted. This works mid-recording, because the movie output follows the
  virtual device's primary constituent, so the clip keeps going.
- **Zoom:** pinch anywhere on the preview for digital zoom between and beyond
  the stops. The zoom is clamped to the device limits. The readout on the
  right, like the stop labels, is the zoom factor ÷ the first switch-over
  factor, so 0.5× means ultra-wide and 1× means wide.
- **Orientation:** the clip takes the phone's orientation at the moment
  recording starts and keeps it until it stops.
- The top label shows the active format, for example
  `3840×2160 · 30 fps · HEVC`, and any status or error text. Under it, yellow
  `AF-L` / `AE-L` / `AWB-L` badges show which locks the hub has turned on.
- The screen stays awake while the hub is connected or a recording runs. A
  phone call or sending the app to the background stops the recording and
  finalizes the file ("recording stopped: interrupted"); the hub gets the
  `part.ended` for it.

## Hub connection

On launch, once the camera is configured, the app looks for the hub over mDNS
(`_spielberg._tcp`), connects to `ws://<host>:<port>/node` and does the
handshake from [`../protocol/`](../protocol/README.md): `hello` (with its
`node_id`, label and whether it is recording), `hello.ack`, then a
`capabilities.report` probed from the camera (lenses, zoom range and stops,
formats with fps and codecs, locks, audio inputs). The code lives in
`HubClient.swift` (networking), `Capabilities.swift` (the report) and
`Identity.swift` (Keychain).

The top label shows the link state:

| Shown | Meaning |
| --- | --- |
| `waiting for camera` | The camera is not configured yet (or failed/denied); the hub link starts after it. |
| `searching` | No hub found yet. It connects as soon as one appears. |
| `connected · <hub ip>` | Handshake done and the hub kept the link after the report; it lists this phone. |
| `reconnecting` | The link dropped. Retries with backoff (1, 2, 4, 8, 10 s…). |
| `network permission denied` | Local Network is off for Spielberg. Turn it on in Settings → Privacy & Security → Local Network, then come back to the app. |

After the handshake the app runs the hub's commands: `camera.configure`
(any of: size, fps and codec together, refused with `INVALID_STATE` while
recording; zoom in user units, ramped over `zoom_duration_s` with
`ramp(toVideoZoomFactor:withRate:)` at rate |log2(target/current)| ÷ duration,
or set directly when it is 0; focus / exposure / white-balance locks,
`.locked` or continuous auto, `UNSUPPORTED` if the mode isn't supported;
replies with `applied`, the values in effect), `record.start` (records
the exact file name the hub sends) and `record.stop`. It answers each with
`reply` or `error` and sends `part.started` / `part.ended` (with the file size).
Lens and zoom changes from the hub never swap the capture input, so the clip
keeps going. A zoom-stop tap or pinch on the phone itself is sent as
`settings.changed` (`source: "local"`), debounced to the final value (~0.5 s).
If the link is down when a part event happens, the event is kept and sent after
the next reconnect. A dropped link never stops a recording.

`snapshot.request` (Story 1.6, `Snapshotter.swift`) is answered with `reply`
at once, then one JPEG goes up with `PUT http://<hub>:<port>/snapshots/<request_id>`
(`Content-Type: image/jpeg`, same host and port as the WebSocket, via
`URLSession`). The frame source is an `AVCaptureVideoDataOutput` added next to
the movie output (420f, `alwaysDiscardsLateVideoFrames`); its delegate keeps a
reference to the newest pixel buffer at most 4 times a second (other frames are
dropped unretained), never serves a frame older than about 1 s (`INVALID_STATE`
"frame stale"), and lets go of it when the session stops or is interrupted. The rotate + Lanczos scale to
`max_width` + JPEG encode (Core Image) happen only when a snapshot is asked
for. If the session can't add a video data output next to the movie output, it
falls back to an `AVCapturePhotoOutput` capture at the smallest photo size (set
once during session setup) with `.speed` prioritization. The path in use is logged (`Spielberg snapshot source:`)
and reported as `snapshot_source` in the capabilities report. The movie output is
never touched, so a recording continues. The JPEG has the clip's orientation
while recording (the orientation the clip started with) and the current
horizon-level orientation when idle; the zoom is whatever the camera shows. A
failed capture or upload shows in orange (`snapshot failed: ...`; the hub then
times out) until the next good upload clears it.

`preview.start {max_width, fps, ttl_s}` (Story 1.8, `PreviewPusher.swift`) feeds
the hub's monitor page. The app replies at once (`INVALID_STATE` if the camera
isn't ready or there is no video data output; previews never use the photo
fallback), then pushes one JPEG (quality 0.6, `max_width` wide) about every
`1/fps` s with `PUT http://<hub>:<port>/preview/<node_id>`, from the same
latest-frame buffer and encode path as snapshots. A tick while the previous
frame is still encoding or uploading is dropped, not queued, and a missing or
stale frame is just skipped. It stops `ttl_s` after the latest `preview.start`
(the hub renews it while the page is open), on `preview.stop`, or when the hub
link drops. Nothing is shown on the phone; open the monitor on the hub machine.

`collect.request` (Story 1.7, `Uploader.swift`) is answered with `reply` at
once; the files then upload in the background, one at a time, to the same host
and port: a streaming SHA-256 pass over the file (CryptoKit, 4 MiB blocks),
`HEAD /sessions/<session_id>/files/<filename>` for the hub's committed bytes,
then 8 MiB `PUT` chunks with `Content-Range` from there (a `409` re-HEADs and
continues, counted as a failure with backoff), and `file.complete {bytes,
sha256}` after the last one. If the hub already has every byte and the file is
unchanged (size + mtime), the cached digest is sent without re-hashing; a file
that changes while hashing (still being written) starts over. While the link is
down the uploader waits for it without counting failures. A file missing on the
phone, a `404`, or 8 failures in a row give `file.failed`. Only a hub-style
`session_id` (`YYYYMMDD-HHMMSS(-N)`) is accepted, so a request can't reach
outside `Documents/`. Uploads
never run while the camera records: a `record.start` pauses them after the
current chunk (or hash block) and they resume when the clip stops; entering the
background pauses them too, until the app is active again. The screen stays awake while uploading, and the
status line shows `⬆ 2/3 files 45%` (file 2 of 3, 45 % of it on the hub; `·
hashing`, `· paused`). File events are sent only while linked; after a
reconnect the hub asks again and the upload resumes from the committed bytes.
The app never deletes a clip.

Health: right after the handshake, every 30 s and whenever the battery, thermal
state or audio route changes, the app sends `health.report` (protocol 1.3) with
raw values only (`Health.swift`): battery level and charging (`UIDevice`, battery
monitoring on), free storage (`volumeAvailableCapacityForImportantUsage`), the
thermal state, the current audio input port name (e.g. the DJI receiver), and
the signing expiry read from `embedded.mobileprovision` (`ExpirationDate`; null
without a profile). The hub decides what is low or expiring; reports are not
queued while the link is down (the next one after a reconnect is fresh).

A rejection from the hub (an `error` frame) or a link failure shows in orange
under the state, for example `UNSUPPORTED: ...`; a Keychain problem with the
`node_id` shows in red (`identity not saved: <status>`). A dropped link never
stops the camera or a recording.

Ports: 8765 is the phone WebSocket (open it in the firewall for the LAN); 8766
is the MCP endpoint, bound to `127.0.0.1` only.

Check it from the hub machine (the firewall must allow port 8765 from the LAN):

```sh
cd hub
uv run spielberg-hub                      # terminal 1
uv run python tools/list_devices.py       # terminal 2: devices + latest events as JSON
```

### Identity and label

The `node_id` (a UUIDv4) is created on first launch and, like the label, kept in
the Keychain, so it survives `xtool dev` reinstalls and re-signs. The label
(default from the model on first launch: `iphone11`, `iphone17pro`, …, else
`iphone`) is the name the hub knows this phone by (it goes into clip file
names, e.g. `test-shot_iphone17_01.mov`), so every phone needs its own. The
hub emits `node.label_conflict` if two connected phones share one. Tap the pencil button next to the hub state to
change it. Input is trimmed and lower-cased, then must match
`^[a-z0-9][a-z0-9_-]{0,31}$` (letters, digits, `_` and `-`, up to 32
characters), otherwise it is rejected with a message. A new label reconnects to the hub right away.

## Getting clips off the phone

After `end_session` the hub collects every clip over Wi-Fi into the session
folder (above), verified by size and SHA-256; keep the app open until the status
line clears. The copies on the phone stay. By hand:

Clips are saved as `Documents/<session_id>/<name>_<label>_<NN>.mov`, with the
name the hub chose. In the Files app, open **On My iPhone → Spielberg →
<session_id>** and share or AirDrop a clip, or copy it over USB
from the Finder or another file-transfer tool. To check a clip:

```sh
ffprobe -v error -show_entries stream=codec_name,width,height,r_frame_rate -of compact *_iphone17_*.mov
# expect: hevc 3840x2160 30/1, plus an aac stream
```

Portrait clips may show up as `3840x2160` with a rotation (display matrix)
rather than `2160x3840`. That happens because `AVCaptureMovieFileOutput` can
store the orientation as a track transform instead of rotating the pixels.
Players still show them upright.

## Lessons

What we know from the first build and install (2026-11-28):

- **xtool:** 1.24.0 with the Swift 6.4.3 toolchain (swiftly) and the `darwin`
  Swift SDK. `xtool dev build` compiles cleanly, with no warnings.
- **Plist pass-through:** works. Every key in `Info.plist` (camera, mic and
  local-network usage strings, `NSBonjourServices`, `UIFileSharingEnabled`,
  `LSSupportsOpeningDocumentsInPlace`, `UISupportedInterfaceOrientations`)
  shows up in `xtool/Spielberg.app/Info.plist`. xtool also adds
  `UILaunchScreen`, `UIDeviceFamily [1, 2]` and an iPad orientation list on
  its own.
- **Generated files:** `xtool dev` writes `.bsp/xtool.json` for editor LSP
  support. The xtool template commits it. Set `skipLSP: true` in `xtool.yml`
  to turn it off.
- **Swift mode:** the package uses `swiftLanguageModes: [.v5]`.
  `CameraController` is `@unchecked Sendable` because it confines its work by
  hand (AVFoundation on a serial session queue, `@Published` on main).
- **Install:** `xtool dev` signed the app and installed it on the iPhone 17
  over USB with no workarounds.

Still to check by hand on the phone (Story 1.1):

- [ ] The app launches and asks for camera and mic permission once.
- [ ] The lens toggle and pinch mid-recording give one continuous clip with
      both lenses visible.
- [ ] After 10 minutes untouched, the screen has not locked and the recording
      is still going.
- [ ] `ffprobe` shows hevc 3840x2160 at 30/1 plus aac, in landscape and in
      portrait.
- [ ] The clips show up in the Files app.
- [ ] A phone call or backgrounding the app stops the recording and finalizes
      the file.

Still to check by hand on the phone (Story 1.3):

- [ ] With the hub running, `tools/list_devices.py` shows `iphone17`,
      `model: iPhone18,1`, ultra_wide/wide/telephoto and stops 0.5, 1, 2, 4, 8.
- [ ] After `xtool dev` reinstalls the app, the `node_id` is unchanged.
- [ ] Stopping the hub shows `reconnecting`; restarting it reconnects, and a
      recording in progress keeps going.
- [ ] With Local Network turned off, the app shows `network permission denied`.

Still to check by hand on the phone (Story 1.4):

- [ ] With the hub restarted on the new code and the app reinstalled
      (`xtool dev`), `tools/session_demo.py --name test-shot` makes the phone
      show `● REC test-shot_iphone17_01` for about 10 s, and the manifest and
      `clips.csv` list that file with a start and end time.
- [ ] There is no Record button; the status line shows `idle` when not recording.
- [ ] `--duration 5` stops the phone by itself after about 5 s.
- [ ] Stopping the hub mid-clip keeps the phone recording.

Still to check by hand on the phone (Story 1.5):

- [ ] With the hub restarted and the app reinstalled, `tools/camera_demo.py`
      ramps to telephoto over about 3 s, back to wide, cuts to 2.5×, shows
      `AF-L`, gets `INVALID_STATE` for 1080p, and the clip is one file.
- [ ] A zoom-stop tap on the phone shows up in the manifest's
      `settings_changes` with `source: "local"`.

Still to check by hand on the phone (Story 1.6):

- [ ] With the hub restarted and the app reinstalled, `list_devices` shows
      `snapshot_source` (`video_data_output` expected; `photo_output` means the
      fallback is active).
- [ ] `tools/snapshot_demo.py` saves `idle.jpg` and three `recording-*.jpg`,
      each about 640 px wide, upright, and `recording-2x.jpg` visibly zoomed;
      each arrives within about 1 s.
- [ ] The demo reports one continuous clip, and the clip plays with no gap or
      stutter around the snapshot times (still 4K/30 HEVC in `ffprobe`).

Still to check by hand on the phone (Story 1.7):

- [ ] With the hub restarted and the app reinstalled,
      `tools/session_demo.py --name collect-test` ends `done`: the session
      folder holds `manifest.json`, `clips.csv` and
      `collect-test_iphone17_01.mov`, the sha256 matches the manifest, and
      `ffprobe` shows hevc 3840x2160.
- [ ] The phone shows `⬆ 1/1 files …%` while uploading, and the clip is still
      in the Files app afterwards.
- [ ] Starting a new recording while an upload runs pauses it (`· paused`); it
      finishes after the stop.
- [ ] Turning Wi-Fi off for ~20 s mid-upload and back on resumes from the
      hub's committed bytes (HEAD), not from 0.

Still to check by hand on the phone (Story 4.2, nothing changed in the app):

- [ ] Recording a session, turn the phone's Wi-Fi off for 60 s and on again.
      The phone keeps `● REC` the whole time (status `reconnecting`, then
      connected again). The hub logs `device.offline` within ~15 s and, after
      the reconnect, `node.reconciled {action: kept}`; no `record.stop`. After
      `end_session` the clip is one continuous file (no gap, `ffprobe`
      duration matches the wall time).
