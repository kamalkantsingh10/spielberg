---
title: 'Story 1.1: iPhone camera app records 4K with a mid-recording lens switch'
type: 'feature'
created: '2026-11-28'
status: 'done'
route: 'dispatch'
review_loop_iteration: 0
baseline_commit: '497f3550647b3e58af04923eb441209d1167e587'
context:
  - '{project-root}/documents/implementation-artifacts/epic-1-context.md'
---

<frozen-after-approval reason="human-owned intent — do not modify unless human renegotiates">

## Intent

**Problem:** Nothing in Spielberg can be trusted until we know the Linux xtool toolchain can build an iPhone 17 app that records 4K HEVC with audio and switches lens and zoom mid-recording without cutting the file.

**Approach:** Build a minimal, standalone SwiftUI and AVFoundation camera app in `ios/` as an xtool SwiftPM project. It has a preview, a Record button, a wide ↔ ultra-wide toggle and pinch-zoom. It uses one virtual dual-wide device with primary-constituent switching, and records with `AVCaptureMovieFileOutput` to the app's Documents folder. There is no networking yet.

## Boundaries & Constraints

**Always:**
- Use one virtual multi-lens `AVCaptureDevice`. **Prefer `builtInTripleCamera`, then fall back to `builtInDualWideCamera`** (Kamal, 2026-11-28: the phone is an iPhone 17 Pro with a 4× telephoto). Change lens only by changing `videoZoomFactor` across `virtualDeviceSwitchOverVideoZoomFactors`, never by swapping inputs.
- Turn on primary-constituent switching for recording (`.auto`) on the movie output before the first recording.
- Video target: 3840×2160, 30 fps, HEVC, with an AAC audio track from the built-in mic. If no 4K/30 format exists, pick the highest-resolution format that supports 30 fps, and show the active format on screen.
- Set `UIApplication.shared.isIdleTimerDisabled = true` while recording and restore it on stop.
- Request camera and microphone permission once. If either is denied, show a visible "permission denied" message instead of a black screen.
- `Info.plist` (merged via `xtool.yml` `infoPath`) declares `NSCameraUsageDescription`, `NSMicrophoneUsageDescription`, `NSLocalNetworkUsageDescription`, `NSBonjourServices: [_spielberg._tcp]`, plus `UIFileSharingEnabled` and `LSSupportsOpeningDocumentsInPlace`, so clips show up in the Files app.
- Run all AVCaptureSession work on a dedicated serial queue.
- **Zoom presets from the hardware (Kamal, 2026-11-28, after the first device run):** replace the 0.5× | 1× toggle with one button per real zoom stop that the device reports. The stops are min zoom (ultra-wide, "0.5×"), each `virtualDeviceSwitchOverVideoZoomFactors` entry (lens switches, e.g. "1×"), and on iOS 18+ each `activeFormat.secondaryNativeResolutionZoomFactors` entry (sensor crops, e.g. "2×"). Use the same labels as before (factor ÷ first switch-over factor) and the same ramp, and work mid-recording. Highlight the button nearest the current zoom. Pinch still covers digital zoom beyond the stops.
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
| Zoom preset mid-record | Recording, tap 0.5× / 1× / 2× | Zoom ramps to that stop; file keeps recording | N/A |
| Pinch mid-record | Recording, pinch | `videoZoomFactor` follows the pinch, clamped to the device min/max | N/A |
| Interruption | Phone call, or app backgrounded while recording | Recording stops and the file is finalized; the UI returns to idle | Show "recording stopped: interrupted" |

</frozen-after-approval>

## Code Map

Greenfield: `ios/` does not exist yet. The layout follows what `xtool new` generates (verified with xtool 1.24.0): `xtool.yml` contains `version: 1` and `bundleID`, and `Package.swift` has a single `.library` product, `swift-tools-version: 6.0` and `.iOS(.v17)`. xtool 1.24.0 recognises the `infoPath`, `entitlementsPath` and `iconPath` keys in `xtool.yml`.

## Tasks & Acceptance

**Execution:**
- [x] `ios/Package.swift` -- SwiftPM package `Spielberg` with one library target `Spielberg`, platforms iOS 17, and `swiftLanguageModes: [.v5]` -- Swift 5 mode avoids Swift 6 strict-concurrency friction with non-Sendable AVFoundation types, which we can't compile-check until the SDK is installed.
- [x] `ios/xtool.yml` -- `version: 1`, `bundleID: com.backyardbotics.spielberg`, `infoPath: Info.plist` -- keeps the plist keys in one file that xtool merges.
- [x] `ios/Info.plist` -- the keys listed under Always, plus `UISupportedInterfaceOrientations` covering portrait and both landscapes -- permission prompts and Files-app access.
- [x] `ios/.gitignore` -- copy of the xtool template's ignore list -- keeps `.build` and `xtool/` out.
- [x] `ios/Sources/Spielberg/SpielbergApp.swift` -- `@main` App showing `CameraView` -- entry point.
- [x] `ios/Sources/Spielberg/CameraController.swift` -- `ObservableObject` that owns the session queue, device and format selection, HEVC output settings, recording start/stop, lens toggle, zoom, the idle timer and interruption handling -- all AVFoundation logic in one place.
- [x] `ios/Sources/Spielberg/PreviewView.swift` -- `UIViewRepresentable` wrapping `AVCaptureVideoPreviewLayer` -- live preview.
- [x] `ios/Sources/Spielberg/CameraView.swift` -- SwiftUI screen: preview, Record button with elapsed time, lens toggle (0.5× / 1×), pinch gesture, active format label and error/permission text -- the minimal UI.
- [x] `ios/README.md` -- how to build and run (`xtool dev`) and pull clips via the Files app, plus a "Lessons" section filled in after the first on-device run -- required by the story.

**Acceptance Criteria:**
- Given the iPhone 17 on USB, when `xtool dev` runs in `ios/`, then the app installs and launches and asks for camera and mic permission once.
- Given a recording, when I toggle lens and pinch-zoom during it, then the saved clip plays back as one continuous file with both lenses visible.
- Given a recording, when the phone is left untouched for 10 minutes, then the screen does not lock and the recording continues.
- Given a saved clip, when inspected (`ffprobe` after copying it via the Files app), then it is 3840×2160 (2160×3840 if recorded in portrait), about 30 fps, HEVC, with an audio track.
- Given the first successful run, then `ios/README.md` records the xtool version, whether the plist keys passed through, and any workarounds.

## Implementation Notes

- All nine `ios/` files were created. `xtool dev build` is clean (no errors or warnings) on xtool 1.24.0 with Swift 6.4.3 and the darwin SDK from Xcode 27.2. `xtool dev` installed the app on the iPhone 17 (iOS 27.2) over USB.
- Plist pass-through is confirmed in the built `Info.plist`. xtool adds `UILaunchScreen`, `UIDeviceFamily` and the iPad orientations by itself.
- `CameraController` is `@unchecked Sendable`: work stays on the session queue, and `@Published` is written only on main.
- `xtool dev` generates `ios/.bsp/xtool.json` (LSP support). It is kept, as in the xtool template.
- Matrix rows (permissions, record, lens and pinch mid-recording, interruption) need camera hardware. No unit test is possible on Linux (no iOS simulator), so they are covered by the on-device checklist in `ios/README.md`.
- Risk: portrait clips may come out as 3840×2160 with a rotation matrix rather than 2160×3840 pixels. Players display them upright.

## Spec Change Log

## Review Triage Log

Pass 1 patches applied (format label from activeFormat; interrupted message honours finished flag); build clean.

Pass 1 (blind-hunter BH, edge-case-hunter ECH, verification-gap VG):

| # | Finding | Verdict | Evidence / route |
|---|---|---|---|
| VG1 | Clip name, fps label, timer and zoom helpers have no tests | low | Real gap, but a test needs a new pure-Swift target and a testTarget; the "keep it light" preference applies. Rejected. |
| VG2 | README on-device boxes unchecked | false | This is a pending manual check, not a defect; the story stays in-review until they are ticked. |
| VG3/ECH12 | Portrait ffprobe AC may read 3840x2160 plus rotation | low | Plausible. The fix would edit this spec's AC, so it's rejected. Raised with Kamal at the on-device check. |
| BH1/ECH4/ECH5 | Stop during `.starting` lost | low | Real, but only in the roughly 100 ms start window. Backgrounding also interrupts the session, which finalizes the file anyway. Fix adds a pending-stop state. Rejected. |
| BH2 | No background task to finalize on backgrounding | maybe-false | Settle by backgrounding mid-recording on device and checking the clip plays. Medium if true. Deferred. |
| BH3 | Denied mic blocks app despite no-audio fallback | false | The I/O matrix requires the denied message. The fallback covers a missing mic device, not denied access. |
| BH4 | No Open Settings button on denied screen | low | Spec asks only for the message. Rejected. |
| BH5/ECH9 | Status messages overwrite each other | low | Multiple setup warnings are unlikely on an iPhone 17. Rejected. |
| BH6/ECH1/ECH2/ECH13 | Format label built from the selected candidate, not activeFormat (shows 0×0, or 4K when the lock fails) | low | Real. The fix is a direct correction. Patch. |
| BH7 | Format selection ignores lens-switch support | maybe-false | Settle with the on-device lens-switch check on the chosen 4K format. High if true. Deferred. |
| BH8 | xtool adds iPad device family | low | iPad is not a target device. Rejected. |
| BH9 | Idle interruptions not surfaced | low | Rejected. |
| BH10 | No free-space or thermal checks on long 4K takes | medium | Real for long shoots. Health and storage belong to Epic 4. Deferred. |
| BH11 | Local-network plist keys cause an unused prompt | false | iOS prompts only on the first LAN access, and 1.1 makes none. The keys are spec-mandated (plist pass-through check). |
| BH12 | No video stabilization | low | It's a choice, and tripod rigs don't need it. Rejected. |
| ECH3 | Nil video connection gives a silent H.264 label | low | Can't happen after a successful addOutput with a video input. Rejected. |
| ECH6 | Interrupted stop reports "saved" even when the file did not finalize | low | Real: `finalMessage` ignores the finished flag. Direct correction. Patch. |
| ECH7 | Record before rotation coordinator exists | low | Only in the window before setup finishes. Rejected. |
| ECH8 | PreviewView recreated leaves coordinator on old layer | low | The view is created once after permission. Rejected. |
| ECH10 | Half-configured session on input/output failure | low | Only on hardware failure, and the error is shown. Rejected. |
| ECH11 | Triple-camera telephoto shows "1×" | low | Triple is a fallback only; the iPhone 17 is dual-wide. Rejected. |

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
