# Stack and implementation decisions

These are the implementation choices behind the SPEC. Each one cites its finding in the technical research (`research.md`, adopted companion) by section or source number. Items marked **first-build check** are open until the first story for that component proves them; there is no separate spike phase.

## Hub (Linux machine)

- **MCP server and hub:** one process on the Linux machine. It is the clock leader for sync (CAP-9).
- **Screen recording (CAP-7):**
  - **Primary route:** the direct `org.gnome.Mutter.ScreenCast` D-Bus API (`CreateSession`, then `RecordMonitor`, then `Start`) feeding a GStreamer pipeline: `pipewiresrc`, then VA-API hardware encode, then segmented output (`splitmuxsink`). The audio track records on the same pipeline clock.
  - **Verified on this machine:** 4K capture with no dialog (research §3 [3]).
  - **First-build check:** a constant frame rate on a static screen (add a `videorate` stage); `splitmuxsink` segmenting; behaviour through screen lock and display blanking.
  - **Fallback:** the ScreenCast portal with `persist_mode=2`, saving the new restore token after every Start (research [17]).
  - **Risk:** GNOME may restrict Mutter callers in a future release, so re-check before any Ubuntu upgrade (research [19]).
- **Keypad (CAP-6, CAP-7):**
  - **Reading:** python-evdev, or an equivalent evdev reader, with an exclusive `grab()`, so presses never reach the focused app (research §6).
  - **Permissions:** a udev rule on the keypad's VID/PID (`TAG+="uaccess"`) or the `input` group. **First-build check:** read access at runtime.
  - **Programming:** program the CH57x/CH552-style pad once with `ch57x-keyboard-tool`. Its EEPROM wears out after limited writes.
  - **Not used:** the GlobalShortcuts portal does not exist on GNOME 46.
  - **Buttons:** start, pause/resume, end, and the screen-recording toggle.

## iOS camera node (iPhone 17, iPhone 11)

- **Build:** Swift, SwiftUI and AVFoundation, as a SwiftPM project built and installed with xtool (latest stable 1.24.0; avoid the 2.0 betas until they are stable). Installs go over USB.
  - xtool's Apple ID login has broken across releases, so expect an occasional weekly re-sign failure (research §1 [1][2]).
  - Watch for xtool issue #352: an entitlement silently left off the App ID.
- **Info.plist keys:** `NSCameraUsageDescription`, `NSMicrophoneUsageDescription`, `NSLocalNetworkUsageDescription` and `NSBonjourServices`. Bonjour discovery needs no multicast entitlement (research [5][9]). **First-build check:** xtool passes these keys through.
- **Recording:** foreground only, with the screen kept awake (`isIdleTimerDisabled`) and the app's own UI dimmed.
  - **Lens and zoom changes mid-recording:** use a virtual multi-lens device with `AVCaptureMovieFileOutput` primary-constituent switching (iOS 15+). Never swap the camera input while recording, because that stops the file (research [7]).
- **Health:** report signing expiry (install date + 7 days) and thermal state.

## Android camera node (Redmi, Samsung)

- **Build:** Kotlin with Camera2/CameraX.
- **Lens access, tried in order:**
  1. `CONTROL_ZOOM_RATIO` below 1.0 on camera 0.
  2. `setPhysicalCameraId()`.
  3. Probing camera IDs the phone doesn't advertise, only as a fragile last resort (research §2).
- **Report only what works.** CAP-1 must report only lenses and modes that actually open. **First-build check:** dump `cameraIdList`, physical IDs, hardware level, `CONTROL_ZOOM_RATIO_RANGE` and `SENSOR_INFO_TIMESTAMP_SOURCE` on each phone.
- **Rolling segments:** record in rolling segments below the OEM file-size cap (about 2–4 GB), for example with MediaRecorder `setNextOutputFile`.
- **AE lock may be unsupported on some devices,** so Configure must report a lock that fails rather than fake it.
- **Optional thermal reporting:** `PowerManager.getThermalHeadroom()` feeds Health (report only; no automatic step-down).

## Sync (CAP-9)

- **Clock:** the hub is the clock leader. Phones run NTP-style offset estimation against the hub at session start and then periodically (for example every minute), because uncorrected phone clock drift reaches about 72 ms per hour (research §4 [28]).
- **Logging:** each node logs per-frame or per-segment capture timestamps mapped to the hub clock.
  - **Android:** `SENSOR_TIMESTAMP` with `REALTIME` source.
  - **iOS:** session clock converted to host time via `CMSyncConvertTime`.
  - The offset history goes into the manifest.
- **Screen track:** stamped directly against the hub clock, so a sync beep or flash is optional.
- **Editing caveat:** phone footage is variable frame rate. The manifest must give editors enough to conform to constant frame rate and re-sync in chunks; a single start offset does not hold for 3–4 hours (research [31][32]).

## Collection (CAP-8)

- **Transfer:** Wi-Fi pull by default, with USB as the fast path. Each phone produces roughly 40–52 GB per 4-hour session at 4K30 HEVC, and Wi-Fi transfer can take from 20 minutes to 3 hours per phone (research §5).
- **Storage check:** Health compares free storage against the session's estimated size.
- **Codec:** HEVC at a sensible bitrate to keep sizes in check.
