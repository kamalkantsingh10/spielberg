# Spielberg iOS app

A minimal SwiftUI and AVFoundation camera app, built on Linux with
[xtool](https://github.com/xtool-org/xtool). It records 4K/30 HEVC with AAC
audio and switches between the ultra-wide and wide lens mid-recording without
cutting the file. Story 1.1 has no networking.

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

- **Record:** tap the red button. While recording it turns into a square and a
  red timer shows the elapsed time. Tap it again to stop.
- **Zoom stops:** the row of buttons above Record has one button per real zoom
  stop the camera reports: the ultra-wide (0.5×), each lens switch-over (1×)
  and, on iOS 18+, each native-resolution sensor crop (for example 2×). Tap one
  to ramp the zoom to that stop. The stop nearest the current zoom is
  highlighted. This works mid-recording, because the movie output follows the
  virtual device's primary constituent, so the clip keeps going.
- **Zoom:** pinch anywhere on the preview for digital zoom between and beyond
  the stops. The zoom is clamped to the device limits. The readout on the
  right, like the stop labels, is the zoom factor ÷ the first switch-over
  factor, so 0.5× means ultra-wide and 1× means wide.
- **Orientation:** the clip takes the phone's orientation at the moment you tap
  Record and keeps it until you stop.
- The top label shows the active format, for example
  `3840×2160 · 30 fps · HEVC`, and any status or error text.
- The screen stays awake while recording. A phone call or sending the app to
  the background stops the recording and finalizes the file
  ("recording stopped: interrupted").

## Getting clips off the phone

Clips are saved as `Documents/clip_YYYYMMDD-HHMMSS.mov`. In the Files app, open
**On My iPhone → Spielberg** and share or AirDrop a clip, or copy it over USB
from the Finder or another file-transfer tool. To check a clip:

```sh
ffprobe -v error -show_entries stream=codec_name,width,height,r_frame_rate -of compact clip_*.mov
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

Still to check by hand on the phone:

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
