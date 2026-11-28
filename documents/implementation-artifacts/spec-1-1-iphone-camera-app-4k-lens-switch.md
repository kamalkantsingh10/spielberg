---
title: 'Story 1.1: iPhone camera app records 4K with a mid-recording lens switch'
type: 'feature'
created: '2026-11-28'
status: 'ready-for-dev'
route: 'dispatch'
review_loop_iteration: 0
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Nothing in Spielberg can be trusted until we know the Linux xtool toolchain can build an iPhone 17 app that records 4K HEVC with audio and switches lens and zoom mid-recording without cutting the file.

**Approach:** Build a minimal, standalone SwiftUI and AVFoundation camera app in `ios/` as an xtool SwiftPM project. It has a preview, a Record button, a wide ↔ ultra-wide toggle and pinch-zoom. It uses one virtual dual-wide device with primary-constituent switching, and records with `AVCaptureMovieFileOutput` to the app's Documents folder. There is no networking yet.

## Boundaries & Constraints

**Always:**
- Use one virtual multi-lens `AVCaptureDevice` (`builtInDualWideCamera`, falling back to `builtInTripleCamera`). Change lens only by changing `videoZoomFactor` across `virtualDeviceSwitchOverVideoZoomFactors`, never by swapping inputs.
- Turn on primary-constituent switching for recording (`.auto`) on the movie output before the first recording.
- Video target: 3840×2160, 30 fps, HEVC, with an AAC audio track from the built-in mic. If no 4K/30 format exists, pick the highest-resolution format that supports 30 fps, and show the active format on screen.
- Set `UIApplication.shared.isIdleTimerDisabled = true` while recording and restore it on stop.
- Request camera and microphone permission once. If either is denied, show a visible "permission denied" message instead of a black screen.
- `Info.plist` (merged via `xtool.yml` `infoPath`) declares `NSCameraUsageDescription`, `NSMicrophoneUsageDescription`, `NSLocalNetworkUsageDescription`, `NSBonjourServices: [_spielberg._tcp]`, plus `UIFileSharingEnabled` and `LSSupportsOpeningDocumentsInPlace`, so clips show up in the Files app.
- Run all AVCaptureSession work on a dedicated serial queue.
- **Orientation follows the phone (decision):** the app supports portrait and both landscapes. Use `AVCaptureDevice.RotationCoordinator` (iOS 17): the preview follows `videoRotationAngleForHorizonLevelPreview`, and each recording takes `videoRotationAngleForHorizonLevelCapture` at the moment Record is tapped and keeps it until stop. Landscape clips are 3840×2160 and portrait clips are 2160×3840.

**Never:**
- No hub, WebSocket, mDNS, `node_id` or protocol work (Stories 1.2 and 1.3).
- No entitlements file. No background modes.
- No AVAssetWriter or MultiCam session.
- No deleting of recorded clips.

## I/O & Edge-Case Matrix

| Scenario | Input / State | Expected Output / Behavior | Error Handling |
|----------|--------------|---------------------------|----------------|
| First launch | No permissions granted yet | System prompts for camera, then mic; preview starts | Denied → on-screen "Camera/Mic permission denied — enable in Settings" |
| Record | Tap Record when idle | `.mov` at `Documents/clip_YYYYMMDD-HHMMSS.mov`; button shows recording state and elapsed time | Finish error → show error text and keep the file if it exists |
| Lens toggle mid-record | Recording, tap toggle | Zoom ramps to the other lens's switch-over factor; file keeps recording | N/A |
| Pinch mid-record | Recording, pinch | `videoZoomFactor` follows the pinch, clamped to the device min/max | N/A |
| Interruption | Phone call, or app backgrounded while recording | Recording stops and the file is finalized; the UI returns to idle | Show "recording stopped: interrupted" |

</frozen-after-approval>

## Code Map

Greenfield: `ios/` does not exist yet. The layout follows what `xtool new` generates (verified with xtool 1.24.0): `xtool.yml` contains `version: 1` and `bundleID`, and `Package.swift` has a single `.library` product, `swift-tools-version: 6.0` and `.iOS(.v17)`. xtool 1.24.0 recognises the `infoPath`, `entitlementsPath` and `iconPath` keys in `xtool.yml`.

## Tasks & Acceptance

**Execution:**
- [ ] `ios/Package.swift` -- SwiftPM package `Spielberg` with one library target `Spielberg`, platforms iOS 17, and `swiftLanguageModes: [.v5]` -- Swift 5 mode avoids Swift 6 strict-concurrency friction with non-Sendable AVFoundation types, which we can't compile-check until the SDK is installed.
- [ ] `ios/xtool.yml` -- `version: 1`, `bundleID: com.backyardbotics.spielberg`, `infoPath: Info.plist` -- keeps the plist keys in one file that xtool merges.
- [ ] `ios/Info.plist` -- the keys listed under Always, plus `UISupportedInterfaceOrientations` covering portrait and both landscapes -- permission prompts and Files-app access.
- [ ] `ios/.gitignore` -- copy of the xtool template's ignore list -- keeps `.build` and `xtool/` out.
- [ ] `ios/Sources/Spielberg/SpielbergApp.swift` -- `@main` App showing `CameraView` -- entry point.
- [ ] `ios/Sources/Spielberg/CameraController.swift` -- `ObservableObject` that owns the session queue, device and format selection, HEVC output settings, recording start/stop, lens toggle, zoom, the idle timer and interruption handling -- all AVFoundation logic in one place.
- [ ] `ios/Sources/Spielberg/PreviewView.swift` -- `UIViewRepresentable` wrapping `AVCaptureVideoPreviewLayer` -- live preview.
- [ ] `ios/Sources/Spielberg/CameraView.swift` -- SwiftUI screen: preview, Record button with elapsed time, lens toggle (0.5× / 1×), pinch gesture, active format label and error/permission text -- the minimal UI.
- [ ] `ios/README.md` -- how to build and run (`xtool dev`) and pull clips via the Files app, plus a "Lessons" section filled in after the first on-device run -- required by the story.

**Acceptance Criteria:**
- Given the iPhone 17 on USB, when `xtool dev` runs in `ios/`, then the app installs and launches and asks for camera and mic permission once.
- Given a recording, when I toggle lens and pinch-zoom during it, then the saved clip plays back as one continuous file with both lenses visible.
- Given a recording, when the phone is left untouched for 10 minutes, then the screen does not lock and the recording continues.
- Given a saved clip, when inspected (`ffprobe` after copying it via the Files app), then it is 3840×2160 (2160×3840 if recorded in portrait), about 30 fps, HEVC, with an audio track.
- Given the first successful run, then `ios/README.md` records the xtool version, whether the plist keys passed through, and any workarounds.

## Implementation Notes

## Spec Change Log

## Review Triage Log

## Design Notes

Lens toggle is a zoom ramp on the virtual device, for example:

```swift
let wideFactor = device.virtualDeviceSwitchOverVideoZoomFactors.first?.doubleValue ?? 2.0
let target = device.videoZoomFactor < wideFactor ? wideFactor : device.minAvailableVideoZoomFactor
try device.lockForConfiguration()
device.ramp(toVideoZoomFactor: CGFloat(target), withRate: 8)
device.unlockForConfiguration()
```

On a dual-wide device, zoom factor 1.0 is the ultra-wide lens (shown as "0.5×") and the switch-over factor (about 2.0) is the wide lens (shown as "1×"). Show the labels as factor ÷ switch-over factor.

## Verification

**Commands:**
- `. ~/.local/share/swiftly/env.sh; cd ios && xtool dev build` -- expected: compiles for iOS with no errors (no device needed; the agent shell must source swiftly first). Run this after writing the code and fix every error and warning it can.
- `cd ios && xtool dev` -- expected: builds, installs and launches on the iPhone (only possible after `xtool setup` with Xcode.xip).
- `ffprobe -v error -show_entries stream=codec_name,width,height,r_frame_rate -of compact <clip>.mov` -- expected: `hevc` at 3840x2160 30/1, plus an `aac` stream.

**Manual checks (if no CLI):**
- Play back a clip with a mid-recording lens switch: one file, no cut, both lenses visible.
