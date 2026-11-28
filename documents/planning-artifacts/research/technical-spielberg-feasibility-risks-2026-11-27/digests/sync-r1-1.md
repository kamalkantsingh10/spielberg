# Digest: Cross-device sync within one frame (sync-r1-1)

Accessed: 2026-11-27 for all entries. Sources were retrieved during this run. Where a claim rests only on a search-result snippet and not a fetched page, that is noted.

## Findings

1. **claim:** A software-only, two-stage method over Wi-Fi reaches under 250 µs sync error on unmodified commodity Android phones. Stage 1 syncs each client's clock to a leader by estimating network delay. Stage 2 estimates and aligns the relative phase of image timestamps. It was released as open-source `libsoftwaresync`.
   - source: https://arxiv.org/abs/1812.09366
   - publisher: arXiv (Ansari et al., Google; linked DOI suggests ICCP 2019)
   - pub_date: 2018-12-21 (v2 2019-06-11)
   - confidence: high (peer-reviewed primary source, but the result is for Android only)
   - class: capability

2. **claim:** RecSync (an Android app built on the method above) reports under 300 µs sync error. It uses min-filtering NTP-style clock sync over a Wi-Fi hotspot, then aligns camera phases. Its timestamping model was checked on 47 Android devices. Clock drift was "less than 1.2 msec per minute" for *most* devices, not all of them. Implication: re-sync periodically, or log offsets across a 3–4 h session, because 1.2 ms/min ≈ 72 ms/h uncorrected, which is more than 2 frames per hour.
   - source: https://arxiv.org/abs/2107.00987 ; repo https://github.com/mobileroboticsskoltech/recsync-android
   - publisher: arXiv / IEEE Sensors 2021 (Akhmetyanov et al., Skoltech)
   - pub_date: 2021-07-02 (v2 2021-08-26)
   - confidence: high for the accuracy claim; medium for how far the drift figure generalizes
   - class: capability / performance
   - note: Two independent papers (findings 1 and 2) agree that ms-level and sub-ms Wi-Fi clock sync is feasible on Android. The second builds on the first, so they are not fully independent.

3. **claim:** Android Camera2 `SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME` means `SENSOR_TIMESTAMP` is in the same timebase as `SystemClock.elapsedRealtimeNanos()` and can be compared with it. `UNKNOWN` means the timestamps are monotonic nanoseconds but "can not be compared to timestamps from other subsystems … or other instances of the same or different camera devices … with accuracy". Implication: on any phone that reports UNKNOWN, mapping frame timestamps to the hub's clock is not guaranteed by the API and must be checked or calibrated per device. Check this on the Redmi and the Samsung specifically.
   - source: https://developer.android.com/reference/android/hardware/camera2/CameraCharacteristics#SENSOR_INFO_TIMESTAMP_SOURCE
   - publisher: Google / Android Developers
   - pub_date: living doc (accessed 2026-11-27)
   - confidence: high
   - class: limit
   - Android also exposes `SENSOR_READOUT_TIMESTAMP` (HARDWARE / NOT_SUPPORTED) with an `onReadoutStarted` callback on supporting devices (same source).

4. **claim:** On iOS, `AVCaptureSession` has a session clock (`synchronizationClock`, formerly `masterClock`) that synchronized outputs are timed against. `CMSyncConvertTime(_:from:to:)` converts times between that clock and `CMClockGetHostTimeClock()`. Sample-buffer PTS can therefore be mapped to host time, and from there to a Wi-Fi-synced wall clock. A developer forum thread reports `synchronizationClock` being nil on iOS 16.1 with no resolution.
   - source: https://developer.apple.com/tutorials/data/documentation/avfoundation/avcapturesession/masterclock.md ; https://developer.apple.com/documentation/coremedia/cmclockgethosttimeclock().md ; https://developer.apple.com/forums/thread/719382
   - publisher: Apple Developer
   - pub_date: living docs; forum thread about 2022
   - confidence: medium. These are search snippets of Apple docs. The full synchronizationClock page did not render when fetched.
   - class: capability
   - Unverified belief (not evidenced this run): no iOS equivalent of RecSync phase alignment was found. Sub-frame iOS ↔ Android alignment by clock sync alone has no published measurement.

5. **claim:** Phone footage is commonly variable frame rate (VFR). One report measured an iPhone 16 Pro (Final Cut Camera) clip at about 29.7–30.3 fps. Editors that expect constant frame rate (Premiere, and Resolve with VFR) show audio/video drift that grows through the clip. A 2025 iPhone 15 Pro Max report describes 1–2 frames of drift at first, growing later. Converting to CFR (HandBrake/ffmpeg) is the usual fix, but it does not always remove the drift.
   - source: https://discussions.apple.com/thread/255921235 ; https://discussions.apple.com/thread/256095059 ; https://community.adobe.com/questions-729/iphone-footage-vfr-converted-to-cfr-in-handbrake-but-sync-still-drifts-1419966
   - publisher: Apple Community / Adobe Community (user forums)
   - pub_date: 2024–2025
   - confidence: medium (several independent user reports, not measured studies)
   - class: reliability-report
   - Implication: per-frame PTS logging plus CFR conforming at ingest is needed. Otherwise a single start offset will not hold for 3–4 h.

6. **claim:** Two unsynchronized cameras of about the same model drifted from roughly a 30-frame offset at the start, to about 53 frames at 1 h and about 24 frames at 2 h. The drift is non-monotonic, partly because the GoPro splits files with a gap of about 0.05 s that varies by unit. Chunked audio cross-correlation (30 s chunks) works locally, but a single global offset "fails at the hour level due to drift". Phone-to-GoPro drift looked roughly linear, so a linear correction across several sync points was proposed.
   - source: https://github.com/mprib/caliscope/discussions/496
   - publisher: GitHub Discussions (caliscope project)
   - pub_date: 2023-11-07 to 2023-12-13
   - confidence: medium (a hands-on account with numbers, but one setup)
   - class: reliability-report / pattern

7. **claim:** DaVinci Resolve waveform Auto Sync finds an initial offset but cannot correct clock-rate drift. Jam-synced timecode also drifts a few frames over a shoot day. The recommended practice for very long takes is to split the take and re-sync each section. Some Resolve users report that waveform auto-sync fails on long clips.
   - source: https://blog.frame.io/2017/05/15/sync-clips-in-davinci-resolve/ ; https://forum.blackmagicdesign.com/viewtopic.php?p=442052 ; https://davinciresolve21.com/blog/davinci-resolve-multicam-sync-off-by-frames
   - publisher: Frame.io blog; Blackmagic forum; third-party guide (2026)
   - pub_date: 2017; various; 2026-07
   - confidence: medium
   - class: limit / pattern

8. **claim:** Drift is better modelled in ppm with periodic re-estimation than as one offset. One open-source alignment library treats drift under 1 ppm as negligible and uses 10 s cross-correlation windows at 48 kHz with a ±5 s search range.
   - source: https://docs.rs/crate/oximedia-align/0.1.6/source/src/audio_align.rs
   - publisher: docs.rs (open-source crate)
   - pub_date: about 2025–2026
   - confidence: low (a code design choice, not a measurement)
   - class: pattern

## Leads worth chasing
- `libsoftwaresync` and RecSync code: how they handle `TIMESTAMP_SOURCE_UNKNOWN` devices, and whether phase alignment holds over hours.
- Measured start latency from a "start recording" command to the first frame (AVAssetWriter / MediaRecorder / MediaCodec). No numbers were found this run.
- An iOS-side sub-ms or ms clock-sync study, for example AVCaptureSession clock vs host clock plus an NTP-style offset to a PC.
- The `sync-audio-tracks` project (from the caliscope thread) and audio-offset-finder accuracy figures.
- A visual and audio sync aid for the Linux screen recording: a periodic beep or flash, or an on-screen ms clock captured by the phones. The caliscope thread suggests an iPhone clock screen (~120 Hz) or a strobe.

## Looked for but could not find
- Published accuracy (in ms) of waveform auto-sync in Resolve or PluralEyes.
- Measured audio-clock ppm drift for the specific phones (iPhone 17 / iPhone 11 / Redmi / Samsung).
- Apple's full synchronizationClock documentation text (the page did not render).
- Any cross-platform (iOS + Android) Wi-Fi sync measurement.
