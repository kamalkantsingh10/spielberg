# Digest: 3–4 hour sessions on phones (long-session-r1-1)

Accessed: 2026-11-27 for all entries. Where a claim rests only on a search-result snippet and not a fetched page, that is noted.

## Findings

1. **claim:** Samsung's stock camera app limits Ultra HD (4K) and 8K video to 10 minutes "to prevent overheating". FHD and HD allow longer recording. This is an OEM camera-app policy. Unverified belief: a custom Camera2 app is probably not bound by this cap, but the thermal cause behind it still applies.
   - source: https://www.samsung.com/us/support/troubleshoot/TSG10004918/
   - publisher: Samsung US Support
   - pub_date: undated (site copyright 2026)
   - confidence: high that the policy exists; low on whether it applies to third-party apps
   - class: limit

2. **claim:** Older Galaxy models (S9) capped 4K60 at 5 min and 4K30 at 10 min. On the newer S23 FE, a Samsung moderator said a 4K30 limit exists but could not state its length.
   - source: https://wccftech.com/galaxy-s9-4k-video-60-fps-5-minutes/ ; https://eu.community.samsung.com/t5/galaxy-s23-series/video-recording-time-limit/m-p/10739569
   - publisher: Wccftech; Samsung EU Community
   - pub_date: 2018; 2024-09
   - confidence: medium
   - class: limit

3. **claim:** LG's support pages cap UHD recording at about 5 minutes for heat and advise FHD or HD for long recording. This is an independent second OEM showing the same pattern: 4K on phones is thermally limited, and 1080p is the long-record mode.
   - source: https://www.lg.com/au/support/product-help/CT30007786-1428058716180
   - publisher: LG Support
   - pub_date: undated
   - confidence: medium (search snippet)
   - class: limit / pattern

4. **claim:** Xiaomi says heat during extended camera use on the Redmi Note 13 Pro+ and 14 Pro+ is "normal". When the phone is too hot it automatically reduces performance, and camera image quality can drop at high temperature. The POCO X7 FAQ covers the camera shutting off automatically while recording. A Xiaomi FAQ says there is no recording-time limit until storage is full, and that long files are split into segments.
   - source: https://www.mi.com/global/support/faq/details/KA-367429/ ; https://www.mi.com/ph/support/faq/details/KA-529873/ ; https://www.mi.com/global/support/faq/details/KA-595779/ ; https://www.mi.com/uk/support/article/KA-06861
   - publisher: Xiaomi Support
   - pub_date: 2024–2026 (models)
   - confidence: medium (search snippets; the KA-06861 fetch returned 403)
   - class: limit / reliability-report

5. **claim:** iPhone 17 / 17 Pro users report the phone heating during camera use within 3–4 minutes. The 17 Pro has a vapor chamber, and the Pro models are said to run cooler than the base 17. No independent measured long-duration (hours) recording test for the iPhone 17 or the iPhone 11 was found.
   - source: https://discussions.apple.com/thread/256164104 ; https://discussions.apple.com/thread/256292483 ; https://www.notebookcheck.net/Apple-iPhone-17-Pro-Leak-reveals-enhanced-cooling-system-for-A19-Pro-and-cameras.1042406.0.html
   - publisher: Apple Community; Notebookcheck
   - pub_date: 2025–2026
   - confidence: low (anecdotes; a "15–25 min 4K60" figure seen in SEO blogs was excluded)
   - class: reliability-report

6. **claim:** An iPhone 13 Pro Max owner reports thermal shutdown while recording outdoors on warm days, often within 15–20 minutes, even on a tripod in shade without a case. A WSJ heat-lamp test found excessive-heat warnings after about 7 minutes on the iPhone 13 Pro and Galaxy S23, and warnings came earlier while recording video. Ambient temperature is a first-order factor.
   - source: https://discussions.apple.com/thread/255035615 ; https://bgr.com/tech/heat-can-kill-your-iphone-battery-this-test-shows-you-how-to-avoid-it
   - publisher: Apple Community; BGR (summarizing WSJ)
   - pub_date: about 2023
   - confidence: medium (two independent sources; the test conditions are extreme)
   - class: reliability-report

7. **claim:** iPhones may pause charging during sustained camera use (observed with Continuity Camera, especially on MagSafe) as thermal and battery protection. "Plugged in" therefore does not guarantee a net-positive battery over 3–4 h. Wired charging is likely better than MagSafe.
   - source: https://tidbits.com/2024/05/25/iphones-pause-magsafe-charging-during-continuity-camera/ ; https://9to5mac.com/?p=951418
   - publisher: TidBITS; 9to5Mac
   - pub_date: 2024-05
   - confidence: medium (two sources; Continuity Camera rather than a custom recording app)
   - class: limit

8. **claim:** Android exposes `PowerManager.getThermalHeadroom()`, a status listener, and a forecast variant (API 30+). Polling more than about once every 10 s returns NaN, and a NaN on the first call means the API is unsupported. A custom app can use these to step down from 4K to 1080p before the OS throttles or kills capture.
   - source: https://developer.android.com/games/optimize/adpf/thermal
   - publisher: Android Developers
   - pub_date: living doc
   - confidence: high (API exists); low (behaviour on the Redmi/Samsung is unknown)
   - class: capability
   - Unverified belief: iOS offers `ProcessInfo.thermalState` with notifications as the equivalent. This was not retrieved this run.

9. **claim:** iPhone 4K30 HEVC is about 170 MB/min (≈10 GB/h), or about 190 MB/min with HDR. H.264 ("Most Compatible") is about 350–375 MB/min (≈21–22 GB/h). One user measured about 28.8 Mbps for 4K30 on a Pro Max (≈13 GB/h). For a 4 h session: about 40–52 GB per phone in HEVC 4K30, or about 85 GB in H.264. 1080p30 was not directly evidenced. Unverified belief: about 60 MB/min H.264 / 40 MB/min HEVC (≈2.4–3.6 GB/h).
   - source: https://www.imore.com/how-shoot-trim-edit-and-share-4k-video-iphone ; https://ios.gadgethacks.com/how-to/turn-off-hdr-video-recording-your-iphone-12-12-pro-reduce-file-sizes-increase-compatibility-0346557/ ; https://forums.macrumors.com/threads/does-anyone-know-the-bitrate-for-video-recorded-on-the-new-iphones-i-cant-for-the-life-of-me-find-it.2202439
   - publisher: iMore; Gadget Hacks; MacRumors forum
   - pub_date: 2017–2021 (older than the freshness target)
   - confidence: medium (several sources agree, but they are old). A custom app sets its own encoder bitrate, so this is a reference point, not a constraint.
   - class: performance

10. **claim:** Real phone-to-PC Wi-Fi file transfer ranges widely: about 5 MB/s (file-manager app), 10–14 MB/s (OpenWrt setup), up to about 45 MB/s in one report. Link rate (Mbps) is far above real throughput. Netgear's example is 130 Mbps link ≈ 4.76 MB/s actual, and the phone's radio is often the bottleneck. At 20–40 MB/s, 50 GB takes about 20–40 min per phone. At 5–10 MB/s it takes 1.5–3 h, and transfers share the AP when several phones pull at once.
    - source: https://www.hardforum.com/threads/slow-data-transfer-speed-android-to-pc.1971482/ ; https://zentalk.asus.com/en/discussion/comment/21248/ ; https://forum.openwrt.org/t/wifi-file-transfer-speed-is-slow/61602 ; https://kb.netgear.com/19668/WiFi-Link-Rate-and-Transfer-Speed
    - publisher: HardForum; ASUS ZenTalk; OpenWrt forum; Netgear KB
    - pub_date: 2019–2020 (old; Wi-Fi 6 phones are likely faster, unverified)
    - confidence: medium for the range; low for Wi-Fi 6 specifics
    - class: performance
    - A vendor claim (2.4 GHz ≈ 15 MB/s, 5 GHz ≈ 30–50 MB/s, from anexplorer.io) was downgraded as marketing.

## Leads worth chasing
- A measured multi-hour recording test (1080p30) on iPhone 15/16/17 with a wired charger and a fan, from a reviewer or a YouTube/forum long-form test.
- The iPhone 11 thermal behaviour during long 1080p recording (it is an old battery as well).
- Whether third-party Camera2 apps on Samsung (for example Open Camera / mcpro24fps / Blackmagic Camera for Android) record 4K past 10 min. That would test whether the cap is app-level only.
- Wi-Fi 6 / 6E phone-to-PC HTTP throughput measurements, and USB-C (USB 2.0 on the iPhone 11 / base phones vs USB 3 on the Pro) as an alternative.
- Battery drain per hour while recording with the screen off, on each device.
- Android MediaRecorder / MP4 4 GB or FAT32 file-size limits (`setMaxFileSize`, `setNextOutputFile`) for long segments.

## Looked for but could not find
- Apple's current official MB/min table for recent iPhones. The support URL tried returned 404.
- Any authoritative hours-long recording endurance measurement for the target phones.
- Battery %/h figures during recording.
- Recent (≤12 months) measured Wi-Fi 6 phone-to-PC transfer speeds.
