# Digest: iOS from Linux (xtool, free Apple ID, AVFoundation), round 1

Accessed: 2026-11-27 for all sources. Dates without a year on GitHub release pages are taken to be 2026, because the issue tracker for the same repo shows 2026 dates. Treat that as an inference.

## Findings

1. **claim:** The xtool CLI builds a SwiftPM package into an iOS app, signs and installs it, talks to Apple Developer Services, and has device subcommands (list, install, uninstall, launch). It runs on Linux, WSL and macOS. The README does not cover free accounts, entitlements, Info.plist handling or Wi-Fi install.
   - source: https://github.com/xtool-org/xtool | publisher: xtool-org (GitHub) | pub_date: live README, undated | confidence: high | class: capability

2. **claim:** The latest stable release is v1.24.0 (26 Oct, marked Latest). It adds Sign in with Apple entitlement support and fixes HTTP 503 errors during Apple ID auth. v2.0.0-beta.1 (16 Nov) and beta.2 (25 Nov) are pre-releases that add Xcode-project support, hot reload (simulator), macOS apps and Metal on Linux via Wine, with "no stability guarantees". v1.23.0 and v1.22.2 (Oct) both forced Apple ID users to log in again, and v1.22.2 changed the device fingerprint used for login. This points to repeated churn in the Apple-auth layer.
   - source: https://github.com/xtool-org/xtool/releases | publisher: xtool-org (GitHub) | pub_date: 2026-10-14 to 2026-11-25 | confidence: high (single primary source; the version is fresh, under 1 month old) | class: version-compat

3. **claim:** Apple ID login fragility is recorded in issues. #404 "Password login fails with HTTP 503 ... refused at Apple's edge" was closed 2026-10-26. #243 (503 on apptokens shows up as a plist decode error) was closed 2026-09-04. #231 "Password login need 2FA" was closed 2026-06-15. These are fixed, but login breaks whenever Apple changes its endpoints.
   - source: https://github.com/xtool-org/xtool/issues?q=is%3Aissue+free+account | publisher: xtool-org (GitHub) | pub_date: 2026-06 to 2026-10 | confidence: high | class: reliability-report

4. **claim:** Entitlement handling has open sharp edges. #352 (open, 2026-10-15): entitlements outside `supportedTypes` stay in the binary, but their capability is never enabled on the App ID, so install fails late. #353 (open, 2026-10-15): mistyped xtool.yml keys (e.g. `entitlements` instead of `entitlementsPath`) are silently ignored. #46 "Support custom entitlements" was closed 2025-05-23, so custom entitlements are supported via `entitlementsPath`.
   - source: https://github.com/xtool-org/xtool/issues?q=is%3Aissue+entitlements | publisher: xtool-org (GitHub) | pub_date: 2025-05 to 2026-10 | confidence: high | class: limit

5. **claim:** Running or installing apps over the network (Wi-Fi) is not implemented. Issue #134 "Running applications via Network" is still open (enhancement, opened 2025-07-18), so plan on USB for install.
   - source: https://github.com/xtool-org/xtool/issues?q=is%3Aissue+free+account | publisher: xtool-org (GitHub) | pub_date: 2025-07-18 | confidence: medium (the open issue implies no network install; not confirmed in docs) | class: limit

6. **claim:** No xtool issue matching camera, AVFoundation or NSCameraUsageDescription problems turned up. A web search for xtool with camera, Info.plist and entitlements returned only generic Apple forum results. Usage-description strings are plain Info.plist keys, not entitlements, so they should not depend on the signing account. That last point is unverified for xtool specifically.
   - source: https://github.com/xtool-org/xtool/issues?q=is%3Aissue+entitlements (absence) | publisher: xtool-org | pub_date: n/a | confidence: low | class: capability

7. **claim:** With free (Personal Team) provisioning, profiles expire 7 days after creation and at most 3 apps can be installed this way. Remote push, IAP, Sign in with Apple, iCloud, Apple Pay, NFC and associated domains need the paid program. Per this secondary source, App Groups, Background Modes, HealthKit, HomeKit, Keychain Sharing and Maps work on free accounts.
   - source: https://expo.dev/blog/apple-developer-program-explained-free-vs-paid | publisher: Expo (secondary) | pub_date: undated | confidence: medium (secondary source; Apple's table checkmarks could not be extracted) | class: limit

8. **claim:** Apple's Supported Capabilities (iOS) page has an "Apple Developer" (free) column, but the checkmarks did not survive extraction. Multicast Networking is not a self-serve row in the table. The page says free accounts "can't distribute apps".
   - source: https://developer.apple.com/help/account/reference/supported-capabilities-ios/ | publisher: Apple | pub_date: live | confidence: medium | class: limit

9. **claim:** Apple DTS (Quinn) said only capabilities listed in the Apple Developer column work for Personal Teams ("no supported way to use capabilities that aren't listed"). He added: "You don't need the multicast entitlement if you're using Bonjour". It is needed only if the app sends or receives multicast itself. A LAN control server/client discovered over Bonjour therefore should not need the multicast entitlement.
   - source: https://developer.apple.com/forums/thread/803362 | publisher: Apple Developer Forums (DTS) | pub_date: 2025-10 | confidence: high | class: capability

10. **claim:** Since iOS 14, LAN access needs `NSLocalNetworkUsageDescription` in Info.plist, plus `NSBonjourServices` listing service types (format `_svc._tcp`). A missing or malformed entry gives error -72008. There is no authorization API (see TN3179), and the prompt has been reported as inconsistent on iOS 17/18.
    - source: https://developer.apple.com/forums/thread/790307 and WWDC20 10110 https://developer.apple.com/videos/play/wwdc2020/10110/ (via search summary) | publisher: Apple | pub_date: 2020; 2025 | confidence: medium (from search snippets; the pages were not fetched individually) | class: capability

11. **claim:** A refresh-only workflow with SideStore stays fragile. A 2026 report: SideStore 0.6.2 on iOS 26.4 cannot refresh itself (#1237). LiveContainer reports apps expiring early despite a refresh. A guide cites a limit of 10 App IDs per 7 days, which can block refreshes. Commits show active fixes in pairing (May 2026).
    - source: https://github.com/SideStore/SideStore/issues/1237 ; https://github.com/LiveContainer/LiveContainer/issues/1247 | publisher: GitHub | pub_date: 2026 (exact date not captured) | confidence: medium | class: reliability-report

12. **claim:** No third-party iPhone app can keep capturing camera video in the background or behind another app. AVCaptureMovieFileOutput recordings stop on backgrounding, and the session is interrupted. Apple DTS (about 3 weeks before 2026-11-27) said there is no supported API or entitlement for non-VoIP apps. `isMultitaskingCameraAccessSupported` is true only for iPad Stage Manager with an external display, for apps with the `voip` background mode (iOS 18+), or with the deprecated multitasking-camera-access entitlement. Inference: recording must stay in the foreground with the screen on. Screen lock means the app goes to the background, which stops recording. `isIdleTimerDisabled` keeps the screen awake, though this source does not confirm that.
    - source: https://developer.apple.com/forums/thread/855269 ; https://developer.apple.com/forums/thread/61406 | publisher: Apple Developer Forums (DTS) | pub_date: ~2026-11; older | confidence: high (background stop); low (idle-timer claim, unverified) | class: limit

13. **claim:** On iOS 15+, AVCaptureMovieFileOutput supports constituent-lens switching *during recording* on virtual multi-lens devices (e.g. dual-wide, triple). You call `setPrimaryConstituentDeviceSwitchingBehaviorForRecording(_:restrictedSwitchingBehaviorConditions:)` and enable `isPrimaryConstituentDeviceSwitchingBehaviorForRecordingEnabled`, and zooming (videoZoomFactor) on the virtual device moves across the ultra-wide and wide lenses without stopping the file. Swapping the session *input* (removing and re-adding a device) makes the movie output stop automatically. The alternative is AVCaptureMultiCamSession plus AVAssetWriter.
    - source: https://developer.apple.com/documentation/avfoundation/avcapturemoviefileoutput/setprimaryconstituentdeviceswitchingbehaviorforrecording(_:restrictedswitchingbehaviorconditions:) ; https://developer.apple.com/forums/thread/101833 | publisher: Apple | pub_date: live doc (iOS 15.0+) | confidence: high (API exists); medium (seamless zoom-across-lens in a recording, inferred from the API's purpose; not tested) | class: capability

## Leads worth chasing
- Apple's capabilities table, read with a browser renderer, to confirm the free-column ticks (Background Modes, Access Wi-Fi Info, Multicast).
- xtool docs on `xtool.yml` `infoPath` merge behaviour, to confirm custom Info.plist keys (NSCameraUsageDescription, NSMicrophoneUsageDescription, NSLocalNetworkUsageDescription, NSBonjourServices) pass through.
- Whether xtool re-signs or refreshes without rebuilding, and whether the free-account App ID limit (10 per 7 days) applies to xtool's App ID creation pattern.
- Thermal and long-run reports for hours-long foreground recording on iPhone 11.
- iPhone 11: confirm it has `builtInDualWideCamera` (wide + ultra-wide) for the lens-switch-in-recording path.

## Looked for but could not find
- Any xtool issue about camera, microphone or local-network permission (none found; the absence is weak evidence).
- An official Apple 2025–2026 change to Personal Team limits (none retrieved).
- Primary evidence for the 10-App-IDs-per-week figure (found only in a secondary guide).
- Direct evidence on `isIdleTimerDisabled` behaviour during long recording.
