---
title: 'technical research: Spielberg feasibility risks'
type: 'technical'
topic: 'Spielberg feasibility risks'
decision: 'Is the v1 Spielberg design feasible as briefed, and which approach should spec and architecture adopt for each risky part?'
source: 'native run + local probes'
status: complete
preset: 'standard'
validation: 'normal'
created: '2026-11-27'
updated: '2026-11-27'
claims_verified: 9
claims_unverified: 7
---

# Technical research: Spielberg feasibility risks

**Decision this research serves:** is the v1 Spielberg design feasible as briefed, and which approach should the spec and architecture adopt for each risky part?

## Executive summary

**Verdict: feasible, with two success criteria re-scoped and four spikes before the architecture is frozen.** Nothing found blocks v1. But the brief's promises of "lens/zoom on any phone" and "4K for 3–4 hours" won't hold on the Android phones.

What drives that answer:

1. **The Linux side is solved, and proven on this machine.** GNOME 46's Mutter ScreenCast D-Bus API recorded the 4K monitor with no permission dialog, using hardware encoding on the AMD GPU [3][19]. The keypad works the same way: there's no GlobalShortcuts portal on GNOME 46, so the hub reads the keypad through an evdev grab [3][25][26].
2. **The phone side carries the risk.**
   - **iOS:** the camera app must stay in the foreground with the screen on for the whole session, because iOS stops recording in the background [6]. xtool works, but its Apple login has broken repeatedly [1][2].
   - **Android:** mid-range Xiaomi and Samsung phones often hide their second lens from third-party apps [11][12][13]. Stock camera apps cap 4K at 5–10 minutes to manage heat (Samsung 10, LG about 5) [34][35]. Many Android phones also cap a single file at 2–4 GB [15].
3. **One-frame sync is achievable only with continuous clock tracking, not a single start sync.** Wi-Fi clock sync reaches under 0.3 ms on Android [27][28]. But most phone clocks drift by under 1.2 ms per minute [28], and phone footage is variable frame rate [31][46]. So the hub must re-sync during the session and log per-frame timestamps.

**Biggest caveat:** the evidence on the actual devices is thin. The exact Redmi and Samsung models are unknown, and nobody has published a multi-hour recording test on these phones. A probe app and a one-hour soak test settle more than further web research could.

## 1. iOS from Linux (xtool, free Apple ID, AVFoundation)

**xtool is active and current.** The latest stable release is 1.24.0 (2026-10-26), and 2.0 betas came out on 16 and 25 November [1][3]. The repo was last pushed on 2026-11-27 and has 129 open issues [3]. Its Apple ID login is the weak point. Releases 1.22.2 and 1.23.0 forced a re-login, and 1.24.0 fixed 503 login errors; issues #404 and #243 record the same failures [1][2]. Expect a weekly re-sign to break occasionally after an Apple-side change.

Two open issues matter here:
- **#352:** an entitlement can be silently left off the App ID, so the install fails late [2].
- **#134:** there's no install over the network, so plan on USB *(medium)* [2].

No xtool issue found mentions camera, microphone or local-network permissions [2] *(low; absence of evidence)*. Those are plain Info.plist keys rather than entitlements, so they should work. That is unverified and is the reason for Spike 1.

**Free Apple ID.** Profiles last 7 days, and at most 3 sideloaded apps fit on a device [4] *(medium; secondary source, since Apple's capability table did not render)*. Apple DTS confirms that LAN discovery over Bonjour does not need the multicast entitlement [5]. The app still needs `NSLocalNetworkUsageDescription` and `NSBonjourServices` [9]. On-device refreshing with SideStore stays fragile on current iOS (#1237) [8].

**Recording constraints:**
- **Foreground only:** no third-party app can capture camera video in the background. A screen lock counts as backgrounding and stops the recording (Apple DTS, November 2026) [6]. The app must keep the screen awake (for example with `isIdleTimerDisabled`, not verified this run) and should dim its own UI.
- **Lens switching:** works mid-recording on iOS 15+. `AVCaptureMovieFileOutput` can move between the lenses of a virtual multi-lens camera while recording [7]. Swapping the camera input instead stops the file [7]. Zooming across lenses without a hitch is inferred from the API's purpose, not tested *(medium)*.

## 2. Android lens and zoom access

Android only *recommends* that phone makers expose all rear lenses to apps as one logical camera. What that camera actually does is up to the maker's camera driver [10]. On real hardware:

- **Xiaomi/Redmi.** The extra lenses are routinely hidden from third-party apps.
  - Reported on the Redmi Note 11 Pro [12], and on the Redmi Note 13 Pro and Redmi 13C (June 2026) [11].
  - The mechanism is an allow-list of app package names in Qualcomm-based firmware [16]. That Xiaomi uses it comes from forum posts *(medium)*.
  - Opening camera IDs the phone doesn't advertise did reach the extra lenses, but Open Camera's developer called it unstable [11].
- **Samsung Galaxy A/M.** These often report a LIMITED camera access level with the ultra-wide blocked (M34, A36) [13]. Some Samsungs list the ultra-wide as a separate camera instead, which can be found by its zoom ratio being below 1.0 [12].
- **Workarounds, in order:**
  1. A zoom ratio below 1.0 on camera 0, so the phone switches to the ultra-wide itself [14] *(medium; not confirmed on an affected device)*.
  2. Selecting the physical lens directly with `setPhysicalCameraId()` [10].
  3. Probing camera IDs the phone doesn't advertise (fragile) [11].
- **Locks.** AE lock "isn't guaranteed to work on all devices"; Open Camera offers an AWB lock and a locked focus mode [15].
- **Files.** Many phones cap a single file at about 2–4 GB, so the app must record in rolling segments [15]. No evidence turned up of a time cap for third-party apps.

## 3. Unattended screen capture on GNOME 46

**Recommended route: the direct Mutter ScreenCast API, verified on this machine [3].**
- **Probe:** an unsandboxed script called `CreateSession`, `RecordMonitor` and `Start`, and got a PipeWire stream 0.01 s later with no prompt.
- **Recording:** `pipewiresrc ! vah264enc ! mp4mux` wrote valid 3840×2160 H.264.
- **Why no dialog:** GNOME developers confirm the API has no per-process access control for unsandboxed callers; sandboxing is the only barrier [19].
- **Risk:** they also say caller restrictions could come later [19], so a future Ubuntu upgrade could break this route *(medium)*.

**Fallback: the ScreenCast portal with `persist_mode=2`.** This machine's portal is version 5, and persistence needs version 4 or later [3][17]. Per the spec, each restore token works once. The service must save the new token after every start, and expect the dialog to return after a monitor change [17]. Only one user report says the token survives a reboot on GNOME [18] *(medium)*. OBS has reports of unreliable tokens [22] *(low)*.

**Tools:**
- **gpu-screen-recorder:** fits well (portal tokens, GPU encode, audio mixing, signal control), but has no file-segmenting option [21].
- **GNOME Shell's built-in screencast:** a poor fit. It encodes in software only and records no audio [20].
- **Own GStreamer pipeline:** the cleanest design. It puts video and an audio track on one clock and can segment without gaps (`splitmuxsink`). Segmenting is unverified.

**Probe caveat:** the 4-second probe produced a 1.73-second clip [3]. On a static screen PipeWire sends frames only when something changes, so the recorder needs a constant-frame-rate stage (inferred).

## 4. Cross-device sync within one frame

**Clock sync.** On Android, software-only clock sync over Wi-Fi reaches under 250 µs (libsoftwaresync, Google) [27] and under 300 µs (RecSync) [28]. The two papers are related, not fully independent. RecSync measured clock drift of under 1.2 ms per minute on most of 47 devices [28]. Left uncorrected, that's about 72 ms per hour, more than two frames. So the hub must re-sync periodically and log offsets for the whole session.

**Timestamps per platform:**
- **Android:** frame timestamps compare to the system clock only if the camera reports `SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME`. `UNKNOWN` gives no such guarantee [29]. Check this on the Redmi and Samsung.
- **iOS:** the capture session clock converts to host time with `CMSyncConvertTime` [30] *(medium)*. No iOS measurement of cross-device accuracy was found. Mixed iOS and Android sync within a millisecond is unmeasured.

**Editing reality.** Phones record variable frame rate (an iPhone 16 Pro clip measured 29.7–30.3 fps) [31], and the drift shows up in editors [46]. In one two-camera test the offset wandered from about 30 to 53 to 24 frames over 2 hours. A single global offset failed; matching audio in 30-second chunks worked [32]. Waveform auto-sync in DaVinci Resolve fixes the starting offset but not drift [33]. The workable pattern: log per-frame timestamps, conform to constant frame rate at import, and re-sync in chunks against several sync points.

## 5. 3–4 hour sessions on phones

**Heat limits 4K:**
- **Samsung:** its stock camera app caps 4K at 10 minutes "to prevent overheating" [34].
- **LG:** caps UHD at about 5 minutes and advises FHD for long recordings [35]. That's two makers with the same pattern.
- **Xiaomi:** says the phone throttles when hot and may stop the camera [36].
- **iPhones:** users report noticeable heat within minutes on the iPhone 17 [44] *(low)*. A heat-lamp test (iPhone 13 Pro, extreme conditions) gave warnings after about 7 minutes [45].

Whether a custom app escapes the 4K cap is unverified. The heat that causes it applies either way.

**Power:** iPhones may pause charging under sustained camera load [37] *(medium; observed with Continuity Camera on MagSafe)*. Being plugged in doesn't guarantee the battery holds for 4 hours. Android offers a thermal-headroom API, so the app can step down from 4K to 1080p before the system throttles it [38].

**Storage:** 4K30 HEVC on iPhone runs about 10–13 GB per hour [39][40]. That's about 40–52 GB per phone for a 4-hour session, or about 85 GB in H.264 *(medium; sources from 2017–2021)*. A custom app sets its own bitrate.

**Transfer:** real phone-to-PC Wi-Fi speeds range from 5 to 45 MB/s [41][42][43]. 50 GB takes anywhere from 20 minutes to 3 hours per phone, and the phones share the access point *(low for Wi-Fi 6; sources from 2019–2020)*.

## 6. USB keypad on Wayland

Cheap CH57x/CH552 macro pads (vendor ID 1189) are plain HID keyboards [23][24]:
- **Programming:** on Linux with `ch57x-keyboard-tool` [24]. The bindings are stored on the pad, and its EEPROM wears out after limited writes, so program it once [24] *(medium; the EEPROM warning comes from a user guide, not the tool's README)*.
- **Reading:** python-evdev's `grab()` makes the hub the only process that receives the keys [25], so presses never leak into the focused app. With a grab, the key codes the pad sends don't matter.
- **Permissions:** a udev rule with `TAG+="uaccess"` or the input group [23][24] *(medium; the cited `uaccess` rule covers programming; read access at runtime is unverified)*.
- **Alternatives:** the GlobalShortcuts portal arrived in GNOME 48 [26] and is confirmed absent here [3]. That leaves the evdev grab as the only route on Ubuntu 24.04.

## Cross-dimension insights

- **The Android phones will probably be fixed-angle cameras.** Hidden lenses (§2), 4K heat caps (§5) and file caps (§2) all point the same way: the Redmi and Samsung will most likely be single-lens 1080p angles with only digital zoom. Real lens and zoom moves would then come from the two iPhones (§1). The brief's criterion "change lens/zoom on any phone" should become "on any phone that exposes it".
- **The screen recording is the easiest track to sync, not the hardest.** The brief listed it as a sync risk. It runs on the hub, which is the clock leader for the whole sync scheme (§4), so its PipeWire buffers can be stamped against the reference clock directly. That makes a sync beep or flash a nice-to-have (inferred, medium).
- **One segment model fits every pause and limit.** Pause and resume (from the brief), the Android file cap (§2), gapless splitting of the screen recording (§3) and chunked re-sync (§4) all need the same thing: numbered segments with per-segment start times and clock offsets in the manifest. It should be one design, not four workarounds.
- **The iPhones face heat and power together.** iOS forces the screen on and the app in the foreground (§1), the camera heats the phone (§5), and charging may pause (§5). Of the four phones, the iPhone 17 as the main camera is the most likely to hit a thermal limit mid-session.
- **Storage and transfer push toward 1080p for secondary angles.** Four phones at 4K is about 200 GB per session and possibly hours of Wi-Fi transfer (§5). At 1080p it's roughly a quarter of that (estimated). Pulling the files over USB at teardown is a reasonable fallback.

## Recommendations

| # | Recommendation | Feeds | Confidence basis |
|---|---|---|---|
| R1 | Screen recorder: direct Mutter ScreenCast D-Bus plus a GStreamer pipeline (VA-API encode, audio on the same clock, segmented output). Keep the portal with a restore token as the fallback route. | Architecture | High: verified locally [3]; future-restriction risk is medium [19] |
| R2 | Keypad: evdev with an exclusive grab in the hub, plus a udev `uaccess` rule; program the pad once with ch57x-keyboard-tool | Architecture | High [24][25][3] |
| R3 | Sync: the hub is the clock leader. Phones re-sync periodically (for example, every minute) and log per-frame timestamps plus offsets into the manifest. Conform to constant frame rate and re-sync in chunks at import. | Architecture, spec | High that it's necessary [28][31][32]; achievable accuracy on iOS is unmeasured |
| R4 | Re-scope the brief's criteria: lens/zoom becomes "on phones that expose it"; resolution becomes "4K on the main camera, 1080p by default on secondaries, step down on thermal warnings" | Brief amendment, spec | Medium: Android evidence comes from similar models, not yours [11][13][34] |
| R5 | One segment model in the manifest covers pause, file caps and re-sync | Spec, architecture | High (follows from §2–§4) |
| R6 | iOS node: foreground-only design with the screen kept awake and dimmed UI; Health reports the thermal state | Spec | High [6] |
| R7 | Collection: Wi-Fi pull by default, USB as the fast path; size estimates go in the Health storage check | Spec | Low on throughput [41] |

**Spikes before architecture is frozen:**
1. **xtool hello-camera:** an xtool-built app with camera, mic, local-network and Bonjour permissions that records with a lens switch mid-file on the iPhone 11 and iPhone 17.
2. **Android camera probe:** on the Redmi and the Samsung, list camera IDs, physical IDs, camera access level, zoom range and the timestamp source.
3. **One-hour soak test:** each phone records 1080p30 (and 4K on the iPhone 17) while plugged in, logging temperature and battery.
4. **Mutter recorder:** a 30-minute segmented recording with audio that keeps a constant frame rate.

## Open questions

- **Exact Redmi and Samsung models, and what they expose.** Answered by Spike 2.
- **Are camera, mic and local-network permissions honoured in xtool builds?** Answered by Spike 1.
- **How far do the iPhone 17 and iPhone 11 last recording in the foreground while charging?** Answered by Spike 3.
- **Does Samsung's 4K cap apply to third-party apps?** Spike 3, run at 4K on the Samsung.
- **What sync accuracy does iOS achieve over Wi-Fi?** Measure with a shared on-screen millisecond clock filmed by all phones.
- **Real Wi-Fi 6 transfer speed from these phones?** A quick test during Spike 3.
- **Does a Mutter screencast keep running through the GNOME lock screen or display blanking?** Spike 4.
- **Will Mutter restrict callers in future GNOME releases?** Watch the GNOME release notes before any Ubuntu upgrade.

## Source appendix

| # | Supports | Publisher | Pub date | Accessed | Confidence |
|---|---|---|---|---|---|
| 1 | xtool releases, versions, auth churn | [xtool-org (GitHub releases)](https://github.com/xtool-org/xtool/releases) | 2026-10 to 2026-11 | 2026-11-27 | high |
| 2 | xtool issues #404, #243, #352, #353, #134 | [xtool-org (GitHub issues)](https://github.com/xtool-org/xtool/issues) | 2025-05 to 2026-10 | 2026-11-27 | high |
| 3 | Local probes: portal interfaces, Mutter capture, xtool release API | Local experiment (`imports/local-probes-2026-11-27.md`) | 2026-11-27 | 2026-11-27 | high |
| 4 | Free Apple ID limits | [Expo blog](https://expo.dev/blog/apple-developer-program-explained-free-vs-paid) | undated | 2026-11-27 | medium |
| 5 | Personal Team capabilities; Bonjour without multicast entitlement | [Apple Developer Forums (DTS)](https://developer.apple.com/forums/thread/803362) | 2025-10 | 2026-11-27 | high |
| 6 | No background camera capture | [Apple Developer Forums (DTS)](https://developer.apple.com/forums/thread/855269) | 2026-11 | 2026-11-27 | high |
| 7 | Lens switching during recording | [Apple Developer Documentation](https://developer.apple.com/documentation/avfoundation/avcapturemoviefileoutput/setprimaryconstituentdeviceswitchingbehaviorforrecording(_:restrictedswitchingbehaviorconditions:)) | live (iOS 15+) | 2026-11-27 | high |
| 8 | SideStore refresh fragility | [SideStore (GitHub)](https://github.com/SideStore/SideStore/issues/1237) | 2026 | 2026-11-27 | medium |
| 9 | Local network usage keys | [Apple Developer Forums](https://developer.apple.com/forums/thread/790307) | 2025 | 2026-11-27 | medium |
| 10 | Android multi-camera API, physical IDs | [Android Developers](https://developer.android.com/media/camera/camera2/multi-camera) | live | 2026-11-27 | high |
| 11 | Redmi aux lenses hidden; undeclared-ID workaround | [Open Camera (SourceForge) #1343](https://sourceforge.net/p/opencamera/tickets/1343/) | 2026-06 | 2026-11-27 | high |
| 12 | Redmi Note 11 Pro single logical camera; Samsung separate wide | [CameraX developers group](https://groups.google.com/a/android.com/g/camerax-developers/c/tIaHMjtwdS4) | 2023-08 to 2024-10 | 2026-11-27 | high |
| 13 | Samsung M34/A36 LIMITED, ultra-wide blocked | [Samsung Community](https://r2.community.samsung.com/t5/Galaxy-M/Request-FULL-Camera2-API-Ultrawide-Access-on-Galaxy-M34/td-p/21183033) | 2023–2025 | 2026-11-27 | medium |
| 14 | Zoom ratio < 1.0 route to ultra-wide | [CameraX developers group](https://groups.google.com/a/android.com/g/camerax-developers/c/QNbqnwfKbhc) | 2025-11 | 2026-11-27 | medium |
| 15 | Lock support; 2–4 GB file caps | [Open Camera help](https://opencamera.org.uk/help.html) | live | 2026-11-27 | high |
| 16 | Qualcomm aux-camera package allowlist | [/e/ Foundation GitLab](https://gitlab.e.foundation/e/os/android_frameworks_base/-/commit/6f19af80813fbb4ee12b1f2423d4d8560d16b737) | undated | 2026-11-27 | medium |
| 17 | ScreenCast persist_mode, single-use restore tokens | [xdg-desktop-portal docs](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.ScreenCast.html) | live | 2026-11-27 | high |
| 18 | Restore token survives reboot on GNOME 45.2 | [KDE Bugzilla #480235](https://bugs.kde.org/show_bug.cgi?id=480235) | 2024-01 | 2026-11-27 | medium |
| 19 | Mutter ScreenCast has no access control for unsandboxed callers; future risk | [GNOME Discourse](https://discourse.gnome.org/t/security-for-mutter-screencast/35009) | 2026-05 | 2026-11-27 | medium-high |
| 20 | GNOME Shell screencast: software only, no audio | [gnome-shell gnome-46 source](https://raw.githubusercontent.com/GNOME/gnome-shell/gnome-46/js/dbusServices/screencast/screencastService.js) | gnome-46 branch | 2026-11-27 | medium-high |
| 21 | gpu-screen-recorder options, no segmenting | [Arch Linux man pages](https://man.archlinux.org/man/gpu-screen-recorder.1.en) | 2026-10 | 2026-11-27 | high |
| 22 | OBS restore-token reports | [OBS issue mirror](https://obs-versions.com/community/issues/13635) | 2024–2026 | 2026-11-27 | low |
| 23 | Cheap macropads as HID; udev; evdev grab | [Hackaday](https://hackaday.com/2025/07/30/linux-fu-the-cheap-macropad-conundrum) | 2025-07 | 2026-11-27 | medium-high |
| 24 | ch57x-keyboard-tool devices, udev rule, EEPROM caveat | [kriomant/ch57x-keyboard-tool (GitHub)](https://github.com/kriomant/ch57x-keyboard-tool) | live | 2026-11-27 | high |
| 25 | python-evdev grab and read loop | [python-evdev docs](https://python-evdev.readthedocs.io/en/latest/tutorial.html) | live | 2026-11-27 | high |
| 26 | GlobalShortcuts portal arrives in GNOME 48 | [GNOME 48 release notes](https://release.gnome.org/48/developers/) | 2025-03 | 2026-11-27 | medium-high |
| 27 | Android Wi-Fi sync < 250 µs | [arXiv 1812.09366 (Ansari et al.)](https://arxiv.org/abs/1812.09366) | 2019-06 | 2026-11-27 | high |
| 28 | RecSync < 300 µs; drift < 1.2 ms/min | [arXiv 2107.00987 (Akhmetyanov et al.)](https://arxiv.org/abs/2107.00987) | 2021-08 | 2026-11-27 | high |
| 29 | Android timestamp source semantics | [Android Developers reference](https://developer.android.com/reference/android/hardware/camera2/CameraCharacteristics#SENSOR_INFO_TIMESTAMP_SOURCE) | live | 2026-11-27 | high |
| 30 | iOS session clock to host time | [Apple Developer Documentation](https://developer.apple.com/documentation/coremedia/cmclockgethosttimeclock()) | live | 2026-11-27 | medium |
| 31 | iPhone footage VFR | [Apple Community](https://discussions.apple.com/thread/255921235) | 2024 | 2026-11-27 | medium |
| 32 | Multi-hour drift; chunked audio sync | [caliscope (GitHub Discussions)](https://github.com/mprib/caliscope/discussions/496) | 2023-12 | 2026-11-27 | medium |
| 33 | Resolve auto-sync fixes offset, not drift | [Frame.io blog](https://blog.frame.io/2017/05/15/sync-clips-in-davinci-resolve/) | 2017-05 | 2026-11-27 | medium |
| 34 | Samsung 4K 10-minute cap for heat | [Samsung US Support](https://www.samsung.com/us/support/troubleshoot/TSG10004918/) | undated (2026 site) | 2026-11-27 | high |
| 35 | LG UHD ~5-minute cap | [LG Support](https://www.lg.com/au/support/product-help/CT30007786-1428058716180) | undated | 2026-11-27 | medium |
| 36 | Xiaomi throttling and camera stop when hot | [Xiaomi Support](https://www.mi.com/global/support/faq/details/KA-367429/) | 2024–2026 | 2026-11-27 | medium |
| 37 | iPhone pauses charging under camera load | [TidBITS](https://tidbits.com/2024/05/25/iphones-pause-magsafe-charging-during-continuity-camera/) | 2024-05 | 2026-11-27 | medium |
| 38 | Android thermal headroom API | [Android Developers](https://developer.android.com/games/optimize/adpf/thermal) | live | 2026-11-27 | high |
| 39 | iPhone 4K30 HEVC ~170 MB/min | [iMore](https://www.imore.com/how-shoot-trim-edit-and-share-4k-video-iphone) | 2017–2021 | 2026-11-27 | medium |
| 40 | 4K30 ~28.8 Mbps measured | [MacRumors forums](https://forums.macrumors.com/threads/does-anyone-know-the-bitrate-for-video-recorded-on-the-new-iphones-i-cant-for-the-life-of-me-find-it.2202439) | 2019 | 2026-11-27 | medium |
| 41 | Phone-to-PC Wi-Fi transfer speeds | [HardForum](https://www.hardforum.com/threads/slow-data-transfer-speed-android-to-pc.1971482/) | 2019 | 2026-11-27 | low |
| 42 | Wi-Fi transfer 10–14 MB/s | [OpenWrt forum](https://forum.openwrt.org/t/wifi-file-transfer-speed-is-slow/61602) | 2020 | 2026-11-27 | low |
| 43 | Link rate vs real throughput | [Netgear KB](https://kb.netgear.com/19668/WiFi-Link-Rate-and-Transfer-Speed) | undated | 2026-11-27 | medium |
| 44 | iPhone 17 heat during camera use | [Apple Community](https://discussions.apple.com/thread/256164104) | 2025–2026 | 2026-11-27 | low |
| 45 | Heat-lamp test: warnings at ~7 min | [BGR (summarising WSJ)](https://bgr.com/tech/heat-can-kill-your-iphone-battery-this-test-shows-you-how-to-avoid-it) | 2023 | 2026-11-27 | medium |
| 46 | VFR-to-CFR conversion does not always fix drift | [Adobe Community](https://community.adobe.com/questions-729/iphone-footage-vfr-converted-to-cfr-in-handbrake-but-sync-still-drifts-1419966) | 2025 | 2026-11-27 | medium |

## Staleness map

Computed with `recon_kit.py staleness`. Windows: version-compat 1 month, ecosystem 6 months, capability 12 months, pattern 24 months. The C-numbers are the claim references in `.memlog.md`.

| Claim | Class | Pub | Re-check |
|---|---|---|---|
| C16 Phone-to-PC Wi-Fi 5–45 MB/s | pattern | 2020-01 | **stale** (2022-01) |
| C15 4K30 HEVC ~10–13 GB/h | pattern | 2021-01 | **stale** (2023-01) |
| C11/C12 Android Wi-Fi sync, drift figures | pattern | 2021-08 | **stale** (2023-08) |
| C2 xtool has no Wi-Fi install | version-compat | 2025-07 | **stale** (2025-08) |
| C5 Free Apple ID limits | version-compat | 2025-10 | **stale** (2025-11) |
| C9 Mutter may restrict callers | ecosystem | 2026-05 | **stale** (2026-11-14) |
| C6 Xiaomi/Samsung hide aux lenses | ecosystem | 2026-06 | 2026-12-17 |
| C1 xtool release state | version-compat | 2026-11 | 2026-12-25 |
| C8, C10 GNOME 46 Mutter / portals | version-compat | 2026-11 | 2026-12-27 (or on any Ubuntu/GNOME upgrade) |
| C13 VFR and drift pattern | pattern | 2025 | 2027-01-01 |
| C14 OEM 4K heat caps | capability | 2026 | 2027-01-01 |
| C3, C4, C7 iOS background, lens switching, Android file caps | capability | 2026-11 | 2027-11 |

The earliest re-check date, 2022-01, has already passed. The stale items are older performance figures and slow-moving patterns, and the spikes will replace them with measurements on your own devices. The first claim that will go stale is the Xiaomi/Samsung lens finding, on **2026-12-17**.
