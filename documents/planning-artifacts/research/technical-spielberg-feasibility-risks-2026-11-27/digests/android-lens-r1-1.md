# Digest: Android lens and zoom access (Xiaomi/Redmi, Samsung mid-range), round 1

Accessed: 2026-11-27 for all sources.

## Findings

1. **claim:** Multi-camera arrived in Android 9 (API 28). Android "strongly recommends" that OEMs expose a logical camera over all same-facing physical cameras. This is a recommendation, not a guarantee. What the logical camera does (e.g. switching lenses by zoom or crop) "is entirely dependent on the OEM implementation of the Camera HAL". Physical lenses can be targeted with `OutputConfiguration.setPhysicalCameraId()` on a logical camera with `REQUEST_AVAILABLE_CAPABILITIES_LOGICAL_MULTI_CAMERA`. Opening extra combinations "requires per-device testing". Physical (especially wide) lenses can show strong distortion. `DISTORTION_CORRECTION_MODE` is on by default for most devices.
   - source: https://developer.android.com/media/camera/camera2/multi-camera | publisher: Google (Android Developers) | pub_date: live | confidence: high | class: capability

2. **claim:** On Qualcomm-based ROMs (AOSP/CAF code, which Xiaomi devices appear to share), hidden aux cameras are exposed only to package names in the system property `vendor.camera.aux.packagelist`, with a companion exclude list. The rationale in the code is that third-party apps "cannot handle additional aux camera". Changing the property needs root or a custom ROM. That Xiaomi uses this mechanism comes from forum observations, not Xiaomi documentation.
   - source: https://gitlab.e.foundation/e/os/android_frameworks_base/-/commit/6f19af80813fbb4ee12b1f2423d4d8560d16b737 ; https://community.e.foundation/t/aux-camera-on-xiaomi-mi-mix-3/74768 ; https://forum.fairphone.com/t/camera-camera2-api-missing-features-bugs/83196/31 | publisher: /e/ Foundation; Fairphone forum | pub_date: various, undated in capture | confidence: medium | class: limit

3. **claim:** Redmi Note 11 Pro returns a single logical camera with no wide-angle information. A CameraX team member's `getIntrinsicZoomRatio()` approach worked on a Samsung S21 but not on the Redmi. No fix was posted (thread runs Aug 2023 to Oct 2024).
   - source: https://groups.google.com/a/android.com/g/camerax-developers/c/tIaHMjtwdS4 | publisher: Google CameraX developers group | pub_date: 2023-08 to 2024-10 | confidence: high (for that model) | class: reliability-report

4. **claim:** Open Camera ticket #1343 (2026-06-10): on Redmi Note 13 Pro 5G and Redmi 13C, the extra lenses are not advertised to third-party apps, but a modified build that opens *undeclared* camera IDs did use them. The Open Camera developer declined to merge this, citing model-specific behaviour, instability and crash risk. This is the freshest Redmi evidence and points to probing undeclared IDs as a fragile fallback.
   - source: https://sourceforge.net/p/opencamera/tickets/1343/ | publisher: Open Camera (SourceForge) | pub_date: 2026-06-10 to 2026-06-17 | confidence: high | class: reliability-report

5. **claim:** Several other Xiaomi/Redmi reports: Redmi Note 8T wide-angle unusable in third-party apps, Mi 11 Lite 5G main lens only in Open Camera. Open Camera ticket #1260 (Jul 2025): telephoto and ultra-wide are not detected when the logical camera ID isn't 0.
   - source: https://forums.androidcentral.com/threads/advanced-problem-cannot-use-half-of-cameras.1006740 ; https://sourceforge.net/p/opencamera/tickets/1260 | publisher: Android Central forums; Open Camera | pub_date: 2020-07-29; 2025-07 | confidence: medium (search snippets) | class: reliability-report

6. **claim:** Samsung mid-range (Galaxy A/M) users report the Camera2 hardware level as LIMITED, with the ultra-wide blocked for third-party apps: M34 (main lens only), A36 (ultrawide, macro and front shown as limited), and similar requests for A35, A55 and A04s. No official Samsung statement was found. A CameraX developer reports that some Samsung devices omit the wide lens from the logical list but expose it as a separate camera, selectable via `getIntrinsicZoomRatio() < 1.0`.
   - source: https://r2.community.samsung.com/t5/Galaxy-M/Request-FULL-Camera2-API-Ultrawide-Access-on-Galaxy-M34/td-p/21183033 ; https://groups.google.com/a/android.com/g/camerax-developers/c/tIaHMjtwdS4 | publisher: Samsung Community (user posts); CameraX group | pub_date: 2023–2025 (approx.) | confidence: medium (anecdotal, but repeated across models) | class: limit

7. **claim:** Google CameraX team advice (Nov 2025): check `CONTROL_ZOOM_RATIO_RANGE` on back camera "0". If the lower bound is below 1.0 (e.g. 0.6), setting `CONTROL_ZOOM_RATIO` to it reaches the ultra-wide through the HAL's logical-camera switching. Alternatively, target the wide lens with `setPhysicalCameraId()`, but smooth zoom across lenses may not work that way. The thread does not say whether the zoom-ratio path worked on the affected (unnamed) device.
   - source: https://groups.google.com/a/android.com/g/camerax-developers/c/QNbqnwfKbhc | publisher: Google CameraX developers group | pub_date: 2025-11-13 / 2025-11-20 | confidence: medium | class: capability

8. **claim:** Open Camera's help page says "Some other devices do not allow third party applications to access their multiple cameras at all." It also says AE lock "isn't guaranteed to work on all devices", an AWB lock toggle exists, and a Locked focus mode exists. On recording length: "many Android devices set a maximum file size (typically around 2GB or 4GB)," which the app cannot work around. Open Camera also offers a max-duration option.
   - source: https://opencamera.org.uk/help.html | publisher: Open Camera (Mark Harman) | pub_date: live | confidence: high | class: limit

## Leads worth chasing
- Identify the exact Redmi and Samsung models, then dump `CameraManager.cameraIdList`, `getPhysicalCameraIds()`, `INFO_SUPPORTED_HARDWARE_LEVEL` and `CONTROL_ZOOM_RATIO_RANGE` with a Camera2 probe app (e.g. "Camera2 API Probe"). This is the decisive test; no amount of web evidence replaces it.
- Whether CameraX `Recorder` / MediaRecorder on these OEMs auto-splits at 4 GB (`setNextOutputFile` / `MEDIA_RECORDER_INFO_MAX_FILESIZE_APPROACHING`). Rolling segments avoid the cap.
- Whether Samsung Camera Extensions or the "Camera SDK" opens lenses on A-series for third-party apps (not retrieved).
- Whether changing `CONTROL_ZOOM_RATIO` mid-recording on a logical camera causes a lens switch without session reconfiguration on these OEMs (only Pixel behaviour is documented).
- How CameraX exposes AE/AWB lock (via Camera2Interop `CONTROL_AE_LOCK` / `CONTROL_AWB_LOCK`), and per-OEM honour of these.

## Looked for but could not find
- Official Xiaomi or Samsung documentation on third-party lens access or whitelists.
- An OEM-imposed 10-minute recording cap for third-party apps (no evidence retrieved; only the 2–4 GB file-size cap was evidenced).
- FreeDcam reports (not reached within budget).
- 2026 evidence on Samsung A-series HAL level changes (One UI 7/8).
