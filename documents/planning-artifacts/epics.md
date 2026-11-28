---
status: final
stepsCompleted: [1, 2, 3, 4]
inputDocuments:
  - documents/specs/spec-spielberg/SPEC.md
  - documents/specs/spec-spielberg/stack.md
  - documents/specs/spec-spielberg/device-fleet.md
  - documents/specs/spec-spielberg/architecture-diagrams.md
  - documents/planning-artifacts/research/technical-spielberg-feasibility-risks-2026-11-27/research.md
  - documents/planning-artifacts/architecture/architecture-spielberg-2026-11-28/ARCHITECTURE-SPINE.md
---

# Spielberg - Epic Breakdown

## Overview

This document breaks Spielberg into epics and stories. There is no separate PRD or architecture document: the spec (`documents/specs/spec-spielberg/`) plays both roles. Its capabilities become the FRs, its constraints the NFRs, and `stack.md` supplies the technical requirements.

## Requirements Inventory

### Functional Requirements

- **FR1 (CAP-1):** The agent can list connected devices and each device's real capabilities: lenses, zoom range, resolutions and fps. Only options that actually work are reported.
- **FR2 (CAP-2):** The agent can read each device's battery, free storage, temperature, connection state and iOS signing expiry.
- **FR3 (CAP-2):** The agent is warned before and during a session about low battery, low storage, or an iOS app expiring within the session's window.
- **FR4 (CAP-3):** The agent can set lens, zoom, resolution and fps on any phone, including while it records, without stopping the clip.
- **FR5 (CAP-3):** The agent can lock focus, exposure and white balance per phone. A lock the device doesn't support is reported as failed, not faked.
- **FR6 (CAP-4):** The agent can grab a low-res snapshot from any camera, recording or idle, without interrupting a recording.
- **FR7 (CAP-5):** The agent can create a session in a folder of its choosing.
- **FR8 (CAP-5):** The agent can start and stop recording on any subset of cameras.
- **FR9 (CAP-5):** The agent can add timestamped markers, which land in the manifest.
- **FR10 (CAP-6):** The user can start, pause/resume and end the whole shoot from a USB macro keypad.
- **FR11 (CAP-6):** A keypad pause stops every device and holds against agent commands until the user resumes.
- **FR12 (CAP-6):** The agent is notified of every keypad press.
- **FR13 (CAP-7):** The user can switch screen recording of the main monitor on and off with a dedicated keypad button, with no dialog. The agent cannot start it and is notified of every change.
- **FR14 (CAP-8):** At the end of a session, full-quality files from every phone and the screen are collected into the session folder.
- **FR15 (CAP-8):** Each session folder holds a `manifest.json` with devices, settings, ordered segments, start times, clock offsets and markers.
- **FR16 (CAP-9):** All angles, the screen included, line up in the edit within one frame (about 33 ms at 30 fps) at any point in a 3–4 hour session, using manifest timestamps and scratch audio.

### NonFunctional Requirements

- **NFR1:** The agent interface is MCP. The hub and MCP server run on the Linux machine (Ubuntu 24.04, GNOME 46, Wayland). There is no Raspberry Pi.
- **NFR2:** The fleet is fixed: iPhone 17 (main camera, master audio from a DJI-style mic), iPhone 11, a Redmi and a Samsung. Every phone records scratch audio.
- **NFR3:** The camera apps are native. iOS uses Swift and AVFoundation, built on Linux with xtool and signed with a free Apple ID. Android uses Kotlin with Camera2/CameraX.
- **NFR4:** Full-quality video stays on the phones during a shoot. Only snapshots, status and control messages travel over Wi-Fi.
- **NFR5:** Recording is selective record-all: live cameras record continuously, and the editors decide the cuts.
- **NFR6:** 4K is the target on every phone. A phone records lower only if it can't do 4K.
- **NFR7:** A session runs 3–4 hours, pauses included.
- **NFR8:** The iOS app stays in the foreground with the screen awake.
- **NFR9:** Free Apple ID limits: the app expires after 7 days, a device holds at most 3 sideloaded apps, and installs go over USB.
- **NFR10:** Recordings are split into segments (pause/resume; Android caps a file at about 2–4 GB), and the manifest lists them in order.
- **NFR11:** The keypad always overrides the agent, and screen recording is controlled only from the keypad.
- **NFR12:** Phones run on charging cables. The user handles overheating by pausing; there is no automatic thermal management.

### Additional Requirements

From `stack.md`. Items marked "(first-build check)" are proven in the first story that touches them.

- **Hub:** the MCP server and hub are one process on the Linux machine, and the hub is the clock leader.
- **Screen recording:** the Mutter ScreenCast D-Bus API feeds GStreamer (`pipewiresrc`, then VA-API encode, then `splitmuxsink`), with an audio track on the same clock.
  - (first-build check) constant frame rate, segmenting, and behaviour through screen lock.
  - Fallback: the portal with `persist_mode=2`.
- **Keypad:** an evdev reader with an exclusive grab, plus a udev `uaccess` rule (first-build check: read access at runtime). Program the pad once with `ch57x-keyboard-tool`. Buttons: start, pause/resume, end, screen toggle.
- **iOS node:**
  - SwiftPM project built with xtool 1.24.x, installed over USB.
  - Info.plist keys: camera, mic, local network, Bonjour (first-build check: xtool passes them through).
  - Lens and zoom changes mid-recording: virtual multi-lens device with primary-constituent switching. Never swap the input while recording.
  - Screen kept awake, UI dimmed.
  - Health reports signing expiry and thermal state.
- **Android node:**
  - Lens access tried in order: zoom ratio below 1.0, then `setPhysicalCameraId()`, then undeclared IDs as a last resort.
  - Probe (first-build check): device model, camera IDs, physical IDs, hardware level, zoom range, timestamp source.
  - Rolling segments below the file cap.
  - Thermal headroom feeds Health (report only).
- **Discovery:** phones find the hub over Bonjour/mDNS on the LAN.
- **Sync:**
  - NTP-style offset estimation against the hub at session start and periodically (for example every minute).
  - Per-segment and per-frame capture timestamps mapped to the hub clock (Android `SENSOR_TIMESTAMP` REALTIME; iOS `CMSyncConvertTime`), with the offset history in the manifest.
  - The screen track is stamped against the hub clock.
  - The manifest supports conforming to constant frame rate and chunked re-sync.
- **Collection:** Wi-Fi pull by default, with USB as the fast path. HEVC encoding. Health compares free storage against the estimated session size (about 10–13 GB per hour per phone at 4K30).
- **No starter template;** this is a greenfield repo.
- **Architecture spine:** every story must comply with `ARCHITECTURE-SPINE.md`, rules AD-1 to AD-13. The rules that shape stories most:
  - **AD-5:** every hub-node message and the manifest are defined in `protocol/` first, so `protocol/` comes before both node apps.
  - **AD-1, AD-2:** session state and keypad precedence live only in the hub core.
  - **AD-7, AD-8:** one hub clock and session-wide segments.
  - **AD-13:** recording survives link loss and hub restarts.
  - **Structure:** one monorepo with `protocol/`, `hub/`, `ios/` and `android/`. The hub is a `systemd --user` service, and MCP runs over Streamable HTTP on localhost.

### UX Design Requirements

None. There is no UX document, and the only UI is the phone apps' minimal recording screens.

### FR Coverage Map

- **FR1:** Epic 1 (iPhone 17); Epic 3 (whole fleet). Discover real capabilities.
- **FR2:** Epic 4. Health values per device.
- **FR3:** Epic 4. Warnings against the planned session window.
- **FR4:** Epic 1 (iOS); Epic 3 (Android). Lens, zoom, resolution and fps, including mid-recording.
- **FR5:** Epic 1 (iOS); Epic 3 (Android). Locks, with no faked support.
- **FR6:** Epic 1. Snapshot without interrupting a recording.
- **FR7:** Epic 1. Create a session in a chosen folder.
- **FR8:** Epic 1 (single phone); Epic 3 (any subset of the fleet). Start and stop recording.
- **FR9:** Epic 1. Timestamped markers in the manifest.
- **FR10:** Epic 2. Keypad start, pause/resume and end.
- **FR11:** Epic 2. A pause holds against the agent.
- **FR12:** Epic 2. The agent is notified of every press.
- **FR13:** Epic 2. Keypad-only screen recording with no dialog.
- **FR14:** Epic 1 (basic collection); Epic 4 (resumable uploads, USB adoption, hash check). Files collected into the session folder.
- **FR15:** Epic 1 (basic manifest); Epic 4 (segments and parts); Epic 5 (clock offsets). Complete manifest.
- **FR16:** Epic 5. Alignment within one frame across 3–4 hours.

## Epic List

### Epic 1: The agent films with the iPhone 17
The agent discovers the iPhone 17, checks framing with a snapshot, sets lens and zoom (including mid-recording), starts and stops recording and adds markers. The files land in the session folder with a manifest. This epic builds `protocol/`, the hub core and MCP tools, and the iOS app; the first story is the xtool camera check.
**FRs covered:** FR1, FR4, FR5, FR6, FR7, FR8, FR9, FR14, FR15 (basic)

#### Story 1.8: Kamal's monitor page shows every camera live

**Covers:** new (Kamal, 2026-11-28). This is separate from the agent's snapshot in Story 1.6.

As Kamal,
I want one screen on the hub showing every camera's live low-res picture, its settings and what it is recording,
So that I can see at a glance what the shoot looks like without touching the phones.

**Acceptance Criteria:**

**Given** the hub is running and phones are connected
**When** I open the monitor page in a browser on the hub machine (local-only, e.g. `http://127.0.0.1:8767`)
**Then** each camera has a tile with:
- a live preview of about 480 px wide at about 2 fps, shown whether or not it is recording
- its label and whether it is connected
- recording status, with the current clip name and timer
- its settings: resolution, fps, codec, lens and zoom, and locks
- phone health once Epic 4 reports it: battery, thermal state and free storage

**And** the page header shows the session id, the state, the elapsed time and the latest markers.

**And** preview frames travel as small JPEGs over the existing link. Full-quality video stays on the phone, and the preview never interrupts or degrades a recording.

**And** the preview runs only while the monitor page is open, so the phones stay cool when nobody is watching.

## Epic 2: Hands-free from the keypad, plus screen recording
The user starts, pauses/resumes and ends the shoot from the keypad. A pause holds against the agent, and the agent is told about every press. The screen-recording button records the monitor with no dialog. A whole session can run from the keypad alone.
**FRs covered:** FR10, FR11, FR12, FR13

### Epic 3: The whole fleet: iPhone 11, Redmi and Samsung
All four phones take part in one shoot, and the agent picks which ones record. This epic builds the Android app; its first story is a probe of each phone's model and usable lenses. The iPhone 11 reuses the Epic 1 app.
**FRs covered:** FR1, FR4, FR5, FR8 (fleet-wide)

### Epic 4: 3–4 hour shoots without losing anything
- Health warnings for battery, storage and signing expiry, checked against the planned session length.
- Recording continues through a Wi-Fi drop or a hub restart.
- Android files split before the size cap.
- Resumable uploads, and files copied over USB are adopted once their hash matches.

**FRs covered:** FR2, FR3, FR14 (hardened), FR15 (segments and parts)

### Epic 5: Every angle lines up within one frame

> **Changed by Kamal, 2026-11-28:** there is no clock sync. Stories 5.1–5.3 are **dropped**.
> - **Why:** the agent films short, named shots, and an editor cuts the session to about 3 minutes. Timing is the hub's clock only: the hub time when each phone reports start and stop, plus wall-clock time.
> - **Exact alignment:** when it's needed, use the editing software's audio-waveform sync.
> - **Story 5.4** (full-length rehearsal) stays as the final check.
Phones sync their clocks against the hub at session start and periodically. The manifest gets frame-accurate times, and the screen track uses the same clock. Verified by filming a millisecond clock with all phones.
**FRs covered:** FR15 (offsets), FR16

## Epic 1: The agent films with the iPhone 17

The agent discovers the iPhone 17, checks framing, sets lens and zoom (including mid-recording), records with markers, and ends with the files and a manifest in the session folder.

### Story 1.1: iPhone camera app records 4K with a mid-recording lens switch

**Covers:** NFR3, NFR6, NFR8 (toolchain first-build checks)

As Kamal,
I want a minimal camera app built on Linux with xtool and installed on my iPhone 17,
So that I know the iOS toolchain, camera, mic and lens switching all work before anything else is built.

**Acceptance Criteria:**

**Given** the `ios/` SwiftPM project with `xtool.yml` declaring the camera, microphone, local-network and Bonjour (`_spielberg._tcp`) keys
**When** I run `xtool dev` with the iPhone 17 on USB
**Then** the app installs, launches, and asks for camera and microphone permission once
**And** a Record button records 3840×2160 at 30 fps HEVC with audio to the app's local storage

**Given** a recording is running on the virtual multi-lens camera
**When** I tap the lens toggle (wide ↔ ultra-wide) and pinch-zoom
**Then** the lens and zoom change without the file stopping, and the saved clip plays back as one continuous file

**Given** the app is recording
**When** I leave the phone untouched for 10 minutes
**Then** the screen does not auto-lock (the idle timer is disabled), and the recording continues

**And** the lessons from this story (xtool version, Info.plist pass-through, any workaround) are recorded in `ios/README.md`

### Story 1.2: Hub daemon accepts nodes over the shared protocol

**Covers:** FR1 (foundation), NFR1; AD-1, AD-3, AD-5, AD-10

As Kamal,
I want the hub running as a background service that phones can find and connect to using one shared message format,
So that every later phone feature plugs into the same contract.

**Acceptance Criteria:**

**Given** `protocol/` contains JSON Schemas for `hello`, the capability report and the error shape (AD-5, AD-10), and `protocol/http.md` exists as a stub
**When** the hub starts as the `systemd --user` unit `spielberg-hub.service`
**Then** it advertises `_spielberg._tcp` over mDNS, listens for WebSocket `/node` on the LAN port from `hub.toml`, and serves MCP over Streamable HTTP on `127.0.0.1` only

**Given** a test client sends a schema-valid `hello` followed by a capability report
**When** the agent calls the MCP tool `list_devices`
**Then** the device appears with its `node_id`, `label` and reported capabilities

**Given** a client sends a `hello` with an unsupported major `v` or an invalid message
**When** the hub processes it
**Then** the hub replies with an `UNSUPPORTED` / error-shaped message and logs an event, and the connection gets no device entry

**And** the hub core has no I/O imports (the hexagonal boundary, AD-1), and its state machine is unit-tested without devices

### Story 1.3: The iPhone joins the hub and reports what it really can do

**Covers:** FR1; AD-9, AD-12

As the cameraman agent,
I want the iPhone 17 to appear in `list_devices` with its real lenses, zoom range, formats, fps, locks and audio inputs,
So that I only ask it for things it can do.

**Acceptance Criteria:**

**Given** the hub is running on the LAN
**When** the iPhone app launches
**Then** it finds the hub by mDNS, opens the WebSocket, and sends `hello` with a persisted UUID `node_id` and the user-set label `iphone17`

**Given** the app has connected
**When** it probes the camera
**Then** it sends a capability report with lenses, zoom range, formats, fps, lock support, `audio_inputs` and `device_clock`, validated against `protocol/` (AD-9)

**Given** local-network permission is denied
**When** the app tries to connect
**Then** it shows a visible "network permission denied" state, not a silent failure

**And** reinstalling the app (weekly re-sign) keeps the same `node_id`

### Story 1.4: The agent records a session on the iPhone, with markers

**Covers:** FR7, FR8, FR9, FR15 (basic); AD-1, AD-6, AD-8, AD-11

As the cameraman agent,
I want to create a session in a folder I choose, start and stop the iPhone's recording, add markers and end the session,
So that a shot is captured without Kamal touching the phone.

**Acceptance Criteria:**

**Given** the iPhone is connected
**When** the agent calls `create_session(folder, planned_duration_s)`
**Then** the hub creates `<folder>/<session_id>/`, moves to `armed`, sends the default `camera.configure` (4K30 HEVC, or the highest reported format), and writes a schema-valid `manifest.json`

**When** the agent calls `start_recording(["iphone17"])` and later `stop_recording(["iphone17"])`
**Then** the phone records, and the hub assigns segment index 1 (AD-8)
**And** both calls return a result per device
**And** the manifest records the segment and the part `iphone17_s001_p01.mov`, with device timestamps from the first and last written frames

**Given** hub control works end to end
**Then** the iOS app's local Record button (the Story 1.1 test control) is removed. The screen shows the preview, the hub connection and recording status, and the current zoom. Recording is controlled only from the hub (Kamal, 2026-11-28).

**When** the agent calls `add_marker("hammer hit")` during recording
**Then** the manifest holds the marker with its hub timestamp

**When** the agent calls `end_session` and then `get_events(since_seq)`
**Then** the state is `ended`, and every state change appears in order in the event log (AD-11)

**And** the manifest is rewritten by atomic replace after every change (AD-6), and a call in the wrong state returns `INVALID_STATE`

### Story 1.5: The agent changes lens, zoom and locks, even mid-recording

**Covers:** FR4, FR5; AD-9

As the cameraman agent,
I want to set lens, zoom, resolution and fps, and lock focus, exposure and white balance on the iPhone,
So that I can reframe a shot while Kamal keeps working.

**Acceptance Criteria:**

**Given** the iPhone is recording
**When** the agent calls `configure_camera` with a new lens or zoom
**Then** the change applies without stopping the recording, and a `settings.changed` fact with a timestamp lands in the manifest

**When** the agent locks focus, exposure or white balance
**Then** the lock applies, or the call returns `UNSUPPORTED` if the device can't do it (no faked support)

**When** the agent changes resolution, fps or codec while the phone is recording
**Then** the call returns `INVALID_STATE`, and the recording is untouched

**When** the agent requests a lens or format outside the capability report
**Then** the call returns `UNSUPPORTED` with the device named

### Story 1.6: The agent checks framing with a snapshot

**Covers:** FR6; AD-4

As the cameraman agent,
I want a low-res snapshot from the iPhone at any time,
So that I can check framing without interrupting a recording.

**Acceptance Criteria:**

**Given** the iPhone is idle or recording
**When** the agent calls `get_snapshot("iphone17")`
**Then** the node uploads a JPEG to `PUT /snapshots/{request_id}`, and the tool returns it to the agent as an image

**And** a snapshot taken while recording causes no gap or dropped segment in the recording
**And** the snapshot HTTP contract is defined in `protocol/http.md`

### Story 1.7: The session ends as one folder with clips and a manifest

**Covers:** FR14, FR15 (basic); AD-4, AD-6

As Kamal's editors,
I want every clip from the session pulled into the session folder next to a complete manifest,
So that nobody hunts for files on phones.

**Acceptance Criteria:**

**Given** a session has ended
**When** collection runs (automatically, or via `collect_files`)
**Then** the iPhone uploads each part to `PUT /sessions/{session_id}/files/{filename}` and sends `file.complete` with its SHA-256

**When** the hub has verified the size and hash
**Then** it marks the part as collected in the manifest, emits `file.collected`, and the session moves to `done`

**Given** a hash mismatch
**When** the hub verifies the file
**Then** the part stays uncollected, an error event is logged, and `collect_files` can retry

**And** the phone never deletes its copy (AD-4), and the session folder holds only `manifest.json` plus the clip files, flat

## Epic 2: Hands-free from the keypad, plus screen recording

Kamal starts, pauses/resumes and ends the shoot from the keypad. A pause holds against the agent, and the agent is told about every press. A dedicated button records the monitor with no dialog. A whole session can run from the keypad alone.

### Story 2.1: The hub reads the keypad exclusively

> **Mapping changed again (Kamal, 2026-11-28, later):** this supersedes the mapping below.
> - **Key 1:** start (resumes if paused).
> - **Key 2:** pause / resume.
> - **Key 3:** stop / end, single press.
> - **Knob press:** screen recording toggle.
> - **No marker from the keypad.** Knob turns are logged only.
> - **Config:** all of it is set in `[keypad.actions]`.
>
> **Hardware and mapping (Kamal, 2026-11-28):**
> - **Pad:** a CH57x 3 keys + clickable knob model with LED backlight (USB `1189:8890`).
> - **Key 1:** start / pause / resume, on one key.
> - **Knob double-press:** end session. A single press is only logged.
> - **Key 2:** screen recording toggle (proposed).
> - **Key 3:** manual marker (proposed).
> - **Knob turns:** logged, no action.
> - **LED:** fixed mode, set when the pad is programmed (not live status).
> - **Supersedes** the "four buttons" wording in 2.1–2.3.

**Covers:** FR12; AD-2, AD-11

As Kamal,
I want my USB macro keypad's buttons read by the hub no matter which window has focus,
So that pressing a button never types into the app I'm using.

**Acceptance Criteria:**

**Given** the CH57x/CH552-class pad is programmed once with `ch57x-keyboard-tool` (the config is committed to `hub/spielberg/adapters/keypad/`)
**And** a udev rule (`TAG+="uaccess"` on its VID/PID) is installed by the hub's setup script
**When** the hub starts with the pad plugged in
**Then** it opens the pad's evdev device by stable path and takes an exclusive `grab()`

**When** I press any of the four buttons (start, pause/resume, end, screen toggle)
**Then** no keystroke reaches the focused app
**And** each press is appended to the event log as its own event type, readable via `get_events`

**Given** the pad is unplugged and plugged back in
**When** it re-enumerates
**Then** the hub re-acquires the grab without a restart, and logs a disconnect/reconnect event

**And** runtime read access works without the hub running as root (first-build check from stack.md)

### Story 2.2: Start, pause, resume and end the shoot from the keypad

**Covers:** FR10, FR11, FR12; AD-2

As Kamal,
I want the keypad to control the whole shoot and always win over the agent,
So that I can run a session without touching a screen or phone.

**Acceptance Criteria:**

**Given** no session exists (`idle`)
**When** I press start
**Then** the hub creates a session in `default_session_dir` from `hub.toml`, makes every connected camera live, and starts recording

**Given** a session is `armed`
**When** I press start
**Then** recording starts with the armed live set, or with every camera if the agent set none

**Given** the session is `recording`
**When** I press pause
**Then** every device stops its segment, and `user_hold` is set
**And** while it's set, any agent command that would start or resume recording returns `USER_PAUSED`

**When** I press pause/resume again
**Then** recording resumes as a new segment with the live set from before the pause

**When** I press end (from `recording` or `paused`)
**Then** the session moves to `ended` and then to `collecting` automatically (`auto_collect`)
**And** the agent's `end_session` is also accepted while paused

**And** every press and the resulting state change appear in the event log, so the agent sees what I did (FR12)
**And** presses that don't apply in the current state are logged and otherwise ignored

### Story 2.3: A keypad button records the screen with no dialog

**Covers:** FR13; AD-2, AD-7, AD-8

As Kamal,
I want one keypad button to switch recording of my main monitor on and off,
So that screen work is captured alongside the cameras without a permission prompt.

**Acceptance Criteria:**

**Given** `screen_on` is toggled on from the keypad while the session is `recording`
**When** the screen adapter starts
**Then** it records the primary monitor through the Mutter ScreenCast D-Bus API into GStreamer (VA-API encode at a constant 30 fps, with a mic or system-audio track on the same pipeline), with no dialog

**And** output is split with `splitmuxsink` into parts `screen_s<NNN>_p<NN>` directly in the session folder, and the manifest records each part's base time on the monotonic clock (AD-7, AD-8)

**When** I toggle `screen_on` in any state other than `recording`
**Then** only the flag changes, and it applies at the next start or resume

**When** I pause, resume or end
**Then** the screen recording pauses, resumes or ends with the cameras

**Given** the agent tries to start screen recording through any MCP tool
**When** the hub receives it
**Then** no such path exists, and screen state changes only via the keypad (AD-2)

**And** a 30-minute test recording confirms a constant frame rate and gapless parts, and the behaviour across screen lock or blanking is recorded in `hub/README.md` (first-build check)
**And** if the Mutter route fails, the fallback (portal with `persist_mode=2`, saving each new restore token) is documented but not built

## Epic 3: The whole fleet: iPhone 11, Redmi and Samsung

All four phones take part in one shoot, and the agent picks which ones record. This epic builds the Android node; the iPhone 11 reuses the Epic 1 app.

### Story 3.1: Probe what the Redmi and Samsung really expose

**Covers:** FR1, FR4 (inputs); spec open questions

As Kamal,
I want a small Android app that reports each phone's model and camera abilities,
So that we know which lenses, zoom range and 4K modes these phones give a third-party app before building the real node.

**Acceptance Criteria:**

**Given** the `android/` Gradle project (AGP 9.2.x, Kotlin 2.3.x, minSdk 28) installed via `adb` on the Redmi and the Samsung
**When** the probe runs
**Then** it shows and saves to a shareable text file:
- model and Android version
- `cameraIdList`
- physical camera IDs per logical camera
- hardware level
- `CONTROL_ZOOM_RATIO_RANGE`
- `SENSOR_INFO_TIMESTAMP_SOURCE`
- 4K30 support
- AE/AWB/AF lock availability

**When** it tries each lens-access route in order (a zoom ratio below 1.0 on camera 0, then `setPhysicalCameraId()`, then probing undeclared IDs)
**Then** it reports which routes actually open a second lens and show a preview

**And** the results are written into `documents/specs/spec-spielberg/device-fleet.md` (models filled in)
**And** Kamal decides whether digital zoom/crop is acceptable on any phone without a reachable second lens, recorded in the spec memlog
**And** the Android recording API (CameraX `Recorder` vs Camera2 + `MediaRecorder`) is chosen from the results and recorded in `android/README.md`

### Story 3.2: The Android phones join the hub

**Covers:** FR1; AD-9, AD-12

As the cameraman agent,
I want the Redmi and Samsung to appear in `list_devices` with only the capabilities that really work,
So that I treat them correctly next to the iPhones.

**Acceptance Criteria:**

**Given** the hub is running
**When** the Android node app launches
**Then** it finds the hub by mDNS, sends `hello` with a persisted UUID `node_id` and label (`redmi` / `samsung`), and sends a capability report validated against `protocol/`

**And** the report lists only lenses and modes the probe proved will open, plus `audio_inputs` and `device_clock` (`elapsedRealtimeNanos`; sync is flagged as degraded if the timestamp source isn't `REALTIME`)

**Given** local-network permission is required by the target SDK and denied
**When** the app tries to connect
**Then** it shows a visible permission-denied state

### Story 3.3: The agent records and configures on Android

**Covers:** FR4, FR5, FR8; AD-7, AD-8, AD-9

As the cameraman agent,
I want to start and stop recording and change lens, zoom and locks on the Android phones exactly as on the iPhone,
So that one set of commands drives every phone.

**Acceptance Criteria:**

**Given** a session is `armed` with an Android phone connected
**When** the hub sends the default `camera.configure` and the agent starts recording on that phone
**Then** it records 3840×2160 at 30 fps HEVC with audio (or the highest format it reports) as `<label>_s<NNN>_p<NN>.mp4`
**And** each part's start and end come from its first and last written frames in `device_clock`

**When** the agent changes lens or zoom while recording
**Then** the recording continues; if the platform needs a new file for the change, the node starts a new part with reason `reconfigure`
**And** a `settings.changed` fact is recorded

**When** the agent asks for a lock or lens the phone can't do, or changes resolution/fps while recording
**Then** the call returns `UNSUPPORTED` or `INVALID_STATE`, exactly as on iOS (AD-9, AD-10)

**And** the screen stays awake while the app is recording

### Story 3.4: Android snapshots and collection

**Covers:** FR6, FR14; AD-4

As the cameraman agent and the editors,
I want snapshots and end-of-session uploads from Android to work like the iPhone's,
So that framing checks and the session folder are the same for every phone.

**Acceptance Criteria:**

**When** the agent calls `get_snapshot("redmi")` while it is idle or recording
**Then** a JPEG arrives via `PUT /snapshots/{request_id}` without interrupting the recording

**When** collection runs
**Then** each part is uploaded via `PUT /sessions/{session_id}/files/{filename}` with `file.complete` and its SHA-256, verified by the hub and marked collected

**And** the Android node never deletes its recordings

### Story 3.5: A four-phone session with the iPhone 11 joining

**Covers:** FR8 (fleet-wide); AD-1, AD-8

As Kamal,
I want all four phones in one session, with the agent choosing which ones record,
So that I get every angle in one folder.

**Acceptance Criteria:**

**Given** the Epic 1 iOS app is installed on the iPhone 11 with the label `iphone11`
**When** it connects
**Then** it reports its own real capabilities (main + ultra-wide), separate from the iPhone 17's

**Given** all four phones are connected
**When** the agent calls `start_recording` on a subset, later adds another camera mid-segment, and then stops one
**Then** the segment index doesn't change, each camera has parts covering only its own live time, and each call returns a result per device

**When** the session ends and collection completes
**Then** one session folder holds every phone's parts plus one manifest listing every device by `node_id` and label

## Epic 4: 3–4 hour shoots without losing anything

Long sessions survive dying batteries, full storage, expiring iOS apps, Wi-Fi drops, hub restarts and file-size caps: nothing is lost without a warning.

### Story 4.1: Health status and warnings before anything is lost

**Covers:** FR2, FR3; AD-11

As the cameraman agent,
I want each device's battery, storage, temperature, mic route and iOS signing expiry, plus warnings judged against the planned session length,
So that I can tell Kamal before a shoot is lost.

**Acceptance Criteria:**

**Given** the nodes send `health.report` periodically with raw values only (`battery_pct`, `charging`, `free_bytes`, `thermal_state`, `audio_route`, and `signing_expires_at` on iOS from the provisioning profile, or install + 7 days)
**When** the agent calls `get_status`
**Then** it gets every device's latest values and connection state

**Given** `create_session` received `planned_duration_s` (default 4 h)
**When** the core evaluates the thresholds from `hub.toml` at create, at start and periodically
**Then** it emits `STORAGE_LOW` when free space < estimated bitrate × remaining time
**And** it emits `SIGNING_EXPIRING` when the expiry falls inside the remaining window
**And** it emits `BATTERY_LOW` when the battery is low and not charging
**And** it checks the hub's own session disk the same way

**When** the master mic's audio route changes (the DJI mic disconnects)
**Then** a health warning appears in the event log

**And** nodes never judge thresholds themselves (AD-11)

### Story 4.2: Recording survives a Wi-Fi drop

**Covers:** NFR7; AD-13

As Kamal,
I want phones to keep recording when the Wi-Fi drops,
So that a network blip never ends a shot.

**Acceptance Criteria:**

**Given** a phone is recording
**When** its connection to the hub is lost
**Then** it keeps recording and keeps trying to reconnect
**And** the hub emits `DEVICE_OFFLINE` after a missed heartbeat (interval from `hub.toml`)

**When** the phone reconnects
**Then** its `hello` reports `{session_id, recording, segment_index, part}`, the hub reconciles, and the agent sees a reconnect event

**Given** the user paused or ended the session while the phone was offline
**When** it reconnects
**Then** the hub brings it into line with the current state, and the manifest stays consistent

**And** this is verified on one iPhone and one Android phone by switching Wi-Fi off for 60 seconds mid-recording

### Story 4.3: The hub recovers from a restart mid-session

**Covers:** NFR7; AD-6, AD-13

As Kamal,
I want a hub crash or restart to pick the session back up,
So that a software hiccup on the PC doesn't stop the phones.

**Acceptance Criteria:**

**Given** a session is `recording` or `paused`
**When** the hub process is killed and systemd restarts it
**Then** the hub reloads the session from its last valid `manifest.json` (not `done`) and resumes the same state, `user_hold` and live set
**And** reconnecting phones are reconciled without being told to stop

**And** a manifest written during the crash is never corrupt (atomic replace, AD-6)
**And** the event log notes the restart, so the agent knows what happened

### Story 4.4: Long recordings split into parts safely

**Covers:** FR15, NFR10; AD-8

As Kamal's editors,
I want long recordings split into ordered parts before any file-size cap,
So that a 4-hour segment never fails or truncates.

**Acceptance Criteria:**

**Given** an Android phone is recording one long segment
**When** its file approaches the OEM size cap (about 2–4 GB, or a configured limit)
**Then** it continues into the next part with reason `file_cap` without a gap the hub can detect
**And** each part has its own first-frame and last-frame timestamps

**And** the iOS node follows the same rule if it hits a size limit
**And** the manifest lists segment → parts in order, so an editor can join them

### Story 4.5: Uploads resume, and USB copies count

**Covers:** FR14; AD-4

As Kamal,
I want interrupted uploads to resume, and files I copy over USB to be accepted,
So that collecting 40–50 GB per phone is reliable and fast when Wi-Fi is slow.

**Acceptance Criteria:**

**Given** an upload is interrupted
**When** the node retries
**Then** it asks `HEAD` for the committed byte count and resumes with `Content-Range` (documented in `protocol/http.md`)

**Given** I copy a phone's files into the session folder over USB
**When** `collect_files` runs
**Then** the hub adopts each file whose size and SHA-256 match the node's part list, and marks it collected

**And** iOS collection runs only in the foreground with the screen awake, and the agent is told if the app was backgrounded
**And** the session reaches `done` only when every part is collected

## Epic 5: Every angle lines up within one frame

Every phone and the screen share the hub's clock throughout a 3–4 hour session, so editors can line up all angles within one frame. The epic ends with the full-length rehearsal that proves the spec's success signal.

### Story 5.1: Phones keep their clocks synced to the hub

**Covers:** FR16; AD-7

As Kamal's editors,
I want every phone's clock measured against the hub at session start and throughout the session,
So that clock drift (up to about 70 ms an hour) is tracked, not guessed.

**Acceptance Criteria:**

**Given** a phone is connected
**When** a session is created, and then at the interval set in `hub.toml` (for example every 60 s)
**Then** the node runs an NTP-style exchange with the hub over the WebSocket, keeps the lowest-round-trip samples, and reports each `clock.sample` in its declared `device_clock`

**And** every sample (`device_ns`, `hub_ns`, round-trip time) lands in the manifest's offset history for that device
**And** sampling continues while recording and paused, and a gap caused by a disconnect is visible in the history
**And** a device whose timestamp source isn't `REALTIME` is marked `sync: degraded` in the manifest and in `list_devices`

### Story 5.2: The manifest carries frame-accurate hub times

**Covers:** FR15, FR16; AD-7, AD-8

As Kamal's editors,
I want every part, marker and settings change expressed on one session timebase,
So that I can place every clip on a shared timeline without manual nudging.

**Acceptance Criteria:**

**Given** a session's parts, markers and `settings.changed` facts, each with raw device timestamps
**When** the hub writes the manifest
**Then** each one gets a `*_hub_ns` value computed only by the hub from the bracketing offset samples (interpolated, never extrapolated beyond the nearest sample without a flag)
**And** the raw `*_device_ns` values are kept

**And** screen parts are placed on `hub_ns` from the pipeline base time on the monotonic clock
**And** the manifest records each device's estimated drift (ppm), so editors can conform variable-frame-rate footage and re-sync in chunks
**And** the manifest still validates against `protocol/manifest.schema.json`

### Story 5.3: Prove alignment with a filmed millisecond clock

**Covers:** FR16

As Kamal,
I want a simple test that shows every angle lines up within one frame,
So that I trust the sync before a real build.

**Acceptance Criteria:**

**Given** a small page or script shows a millisecond clock on the main monitor (captured by the screen recorder) while all four phones film it
**When** I run a 1-hour session and a checker script in `hub/tools/` reads the manifest and samples frames at the start, middle and end
**Then** it reports each device's offset from the screen track at those points
**And** every offset is ≤ 33 ms

**And** any device that fails is named in the report, along with whether it is marked `sync: degraded`

### Story 5.4: Full-length rehearsal: I build, Spielberg films

**Covers:** Spec success signal (all FRs end to end)

As Kamal,
I want one real 3–4 hour build recorded end to end,
So that Spielberg is proven against the spec's success signal.

**Acceptance Criteria:**

**Given** four phones on charging cables, the keypad and the agent connected
**When** I run a 3–4 hour build, including pauses, controlled from the keypad, with the agent choosing cameras and changing lenses
**Then** I touch no phone between setup and teardown (I may pause from the keypad if one gets hot)

**And** the session ends as one folder with every clip and a manifest, collected and hash-verified
**And** the Story 5.3 checker run on this session shows every angle within one frame at the start, middle and end
**And** any warning raised during the session (battery, storage, signing, heat) was visible to the agent before anything was lost
