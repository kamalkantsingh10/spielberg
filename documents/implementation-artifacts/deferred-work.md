- source_spec: `documents/implementation-artifacts/spec-1-1-iphone-camera-app-4k-lens-switch.md`
  summary: Wrap the stop-on-background path in a UIApplication background task so the clip finalizes before suspension.
  evidence: maybe-false (medium if true). Settle by backgrounding mid-recording on the iPhone 17 and checking the clip plays.
- source_spec: `documents/implementation-artifacts/spec-1-1-iphone-camera-app-4k-lens-switch.md`
  summary: Make 4K format selection prefer formats that keep lens switching mid-recording on the virtual device.
  evidence: maybe-false (high if true). Settle with the on-device lens-switch check. If the switch fails, look at the format choice first.
- source_spec: `documents/implementation-artifacts/spec-1-1-iphone-camera-app-4k-lens-switch.md`
  summary: Add a free-space check before recording and a thermal-state warning for long 4K takes.
  evidence: 4K HEVC is about 0.4 GB per minute, and nothing checks the disk or the heat. This belongs with Epic 4 health reporting.
- source_spec: `documents/implementation-artifacts/spec-1-2-hub-daemon-accepts-nodes.md`
  summary: Add a handshake timeout and a heartbeat/idle timeout on /node so half-open or vanished phones are marked offline (DEVICE_OFFLINE).
  evidence: A socket that sends hello and then nothing, or a phone that drops off Wi-Fi uncleanly, stays connected indefinitely. AD-13 heartbeat (Epic 4).
- source_spec: `documents/implementation-artifacts/spec-1-2-hub-daemon-accepts-nodes.md`
  summary: Make get_events cursors survive a hub restart (boot id, or a persisted seq).
  evidence: The EventLog is in memory and seq restarts at 1, so an agent holding since_seq=57 silently gets []. Ties to AD-13 hub-restart recovery (Epic 4).
- source_spec: `documents/implementation-artifacts/spec-1-2-hub-daemon-accepts-nodes.md`
  summary: Refresh the mDNS advertisement when LAN addresses change or appear after start, and skip VPN interfaces (wg*, tun*, zt*).
  evidence: The Advertiser reads addresses once. Under the systemd user unit at login, Wi-Fi may not be up yet. Check in Story 1.3 with the real phone.
- source_spec: `documents/implementation-artifacts/spec-1-2-hub-daemon-accepts-nodes.md`
  summary: Session state machine needs ARMED → idle (cancel) and a COLLECTING failure/retry edge.
  evidence: The transition table has no exit from ARMED except starting, and no way out of a stuck collection. Address in Story 1.4 (create/cancel) and 1.7 (collection).
- source_spec: `documents/implementation-artifacts/spec-1-3-iphone-joins-hub.md`
  summary: Add a check that the capabilities.report the Swift code actually produces passes protocol/ schemas (not only the hand-written example).
  evidence: test_capabilities_fixture.py validates a static JSON file. A Swift-side rename or type change would pass tests and fail only on the device. Mitigated by replacing the fixture with the real on-device report.
- source_spec: `documents/implementation-artifacts/spec-1-4-agent-records-session.md`
  summary: Epic 5 clock sync must sample phone↔hub offsets while cameras are idle too, not only while recording.
  evidence: Kamal's model (2026-11-28) is short agent-chosen shots, with cameras mostly off. Shots that start cold mid-session still need accurate hub_ns for the editor's timeline.
- source_spec: `documents/implementation-artifacts/spec-1-7-collect-files.md`
  summary: Reload finished sessions from their manifest.json on hub start, so collection (and late part events) survive a hub restart.
  evidence: Sessions are kept by session_id in memory only (Story 1.7). After a restart an unfinished collection's uploads get 404 and its manifest stays `collecting`. Pairs with Epic 4 session recovery. A file that is permanently missing on the phone also keeps a session `collecting` forever (collect_files reports it); a "give up" edge could go with this.
- source_spec: none
  summary: Next phase (Kamal, 2026-11-28): a motorised pan/tilt head driven by the hub, so the agent can frame off-centre, not just zoom.
  evidence: Zoom only crops around the centre, so composition is limited to tightness. Explicitly out of scope for the current phase.
- source_spec: none
  summary: Kamal is considering replacing the Android phones (Epic 3 Redmi/Samsung) with a PoE IP camera (4K IMX415, 36x motorised zoom with AF, ONVIF + RTSP H.265) driven by a hub-side "IP camera node" adapter.
  evidence: Proposed 2026-11-28. Before replanning Epic 3, probe the real camera over ONVIF: fps at 4K (many IMX415 boards do only 15-20 fps), bitrate cap, ONVIF zoom speed (ContinuousMove velocity), autofocus behaviour while zooming. Waiting on Kamal for the camera's IP and credentials.
  status: DEFERRED (Kamal, 2026-11-29). Probed; good picture, but 1x is too tight for a desk-height mount. It is only worth it fixed to the ceiling as an overhead camera (1x ≈ whole desk, 36x ≈ 5 cm macro, estimated), and Kamal can't mount it yet. Epic 3 stays as planned for now; the hope is that the other cameras give enough zoom, or the iPhone becomes the overhead camera.
  probe_findings: Found via WS-Discovery on the LAN (DHCP, was .40). ONVIF_ICAMERA / MCL12D2_AF, fw V3.4.5.2. Factory-default login (not recorded here). Main stream rtsp :554/stream0 = HEVC 2592x1944 @ 25 fps + G.711 audio (not 4K/30); stream1 = 704x576. ONVIF accepts any password (auth not enforced) and GetStreamUri leaks the password MD5; RTSP does enforce auth. PTZ: zoom continuous/absolute/relative and 255 presets; GetStatus does not report zoom position. Imaging (focus/exposure) and Recording/Replay services exist. Camera clock is 2018 (no NTP). Zoom confirmed working by eye; zoom/AF speed and close focus at 36x still untested. Overhead mount needs an image flip and a PoE run to the ceiling.
- source_spec: none (Epic 3, Android node, 2026-11-29)
  summary: Android clips hit MediaRecorder's 4 GB cap after about 27 min at 20 Mbit/s; split into _p2 parts before it (Story 4.4), or lower the bitrate.
  evidence: An 8 s 1080p clip on the Realme 2 is 20 MB. Today's shots are short, so it does not bite yet.
- source_spec: none (Epic 3, Android node, 2026-11-29)
  summary: The hub names every clip .mov; Android files are MP4 inside. Use per-platform extensions (CLIP_EXT in core/session.py) if an editor ever minds.
  evidence: ffprobe and editors read them fine; the name is cosmetic.
- source_spec: `documents/implementation-artifacts/spec-4-1-health-status-and-warnings.md`
  summary: Add a test for LocalCameraNode's health.report loop (sent after handshake, every 30 s, restarted after reconnect) with a fake Backend.
  evidence: No test imports LocalCameraNode; a real-hub run on 2026-11-29 showed free_bytes from both local cameras, so it works today but is unguarded.
- source_spec: `documents/implementation-artifacts/spec-4-1-health-status-and-warnings.md`
  summary: Assert the monitor JSON carries hub.disk_warnings and per-device health.warnings while a warning holds.
  evidence: test_monitor_integration.py only checks the empty state; dropping the key would silently hide the amber LOW badge (events and get_status still carry it).
- source_spec: `documents/implementation-artifacts/spec-4-1-health-status-and-warnings.md`
  summary: Check Health.swift on a real iPhone (battery/thermal/route values, embedded.mobileprovision ExpirationDate about 7 days after a free-Apple-ID install).
  evidence: Compiled only; needs the app installed over USB (batched with the other Epic 4 phone steps).
- source_spec: `documents/implementation-artifacts/spec-4-1-health-status-and-warnings.md`
  summary: Measure the hub disk right at create_session for the new session's folder instead of reusing the last periodic reading (up to check_interval_s old).
  evidence: A session folder on another filesystem is judged on the wrong disk for up to 60 s at create.
- source_spec: `documents/implementation-artifacts/spec-4-3-hub-recovers-from-restart.md`
  summary: After a reboot, date open clips' ends from a periodically saved "last alive" time (not the last event), and mark in the manifest where hub_ns switches boots.
  evidence: `_end_rebooted` uses the largest known hub_ns, so a long clip with no events gets a near-zero duration in clips.csv; later state entries use the new boot's clock.
- source_spec: `documents/implementation-artifacts/spec-4-3-hub-recovers-from-restart.md`
  summary: Persist "end estimated" for parts closed by a restart (manifest schema field), and check the screen mp4 is finalised after a kill before marking it collected.
  evidence: The flag lives only in the part.ended event; a SIGKILLed screen recorder may leave an mp4 without a moov.
- source_spec: `documents/implementation-artifacts/spec-4-3-hub-recovers-from-restart.md`
  summary: Flag (health/warning) a phone that keeps recording an ended or rebooted session, and handle a camera that reconnects recording a different session.
  evidence: Only node.orphan_recording is logged; collection can't reach done until someone stops it.
- source_spec: `documents/implementation-artifacts/spec-4-4-long-recordings-split-into-parts.md`
  summary: If a local camera's next part keeps failing to start, force a split or warn the agent before the current part passes the 2 h reserved qtmux index.
  evidence: The backend retries every 10 s of clip time and only logs on the hub; crash-safety would be lost silently past 2 h.
- source_spec: `documents/implementation-artifacts/spec-4-4-long-recordings-split-into-parts.md`
  summary: Test that [[camera]] part_max_s from hub.toml reaches the camera backend.
  evidence: Only config parsing is tested; app.py's assignment is not.
- source_spec: `documents/implementation-artifacts/spec-4-5-uploads-resume-and-usb-copies.md`
  summary: A manual "accept this copy" path (tool) for a clip the phone lost or can no longer upload (app expired), verified another way or on Kamal's say-so.
  evidence: Adoption only completes on the phone's own file.complete sha256, so such a clip stays pending forever.
- source_spec: `documents/implementation-artifacts/spec-4-2-recording-survives-wifi-drop.md`
  summary: On-phone Wi-Fi check skipped by Kamal (2026-11-29, "leave this test and continue"): Wi-Fi off 60 s mid-recording (4.2). The iPhone health check (4.1) was done the same day: iPhone 11 reported battery 25 % not charging, 12.5 GB free, thermal nominal, route 'iPhone Microphone', signing expiry 2026-12-06 (install + 7 days).
  evidence: The reconnect paths are verified only with fake nodes. Do it before the first real shoot.
