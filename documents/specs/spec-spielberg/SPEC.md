---
id: SPEC-spielberg
companions:
  - stack.md
  - device-fleet.md
  - architecture-diagrams.md
  - ../../planning-artifacts/research/technical-spielberg-feasibility-risks-2026-11-27/research.md
  - ../../planning-artifacts/architecture/architecture-spielberg-2026-11-28/ARCHITECTURE-SPINE.md
sources:
  - ../../planning-artifacts/briefs/brief-spielberg-2026-11-27/brief.md
  - ../../planning-artifacts/briefs/brief-spielberg-2026-11-27/addendum.md
---

> **Canonical contract.** This SPEC and the files in `companions:` are the complete, preservation-validated contract for what to build, test, and validate. Source documents listed in frontmatter are for traceability — consult them only if you need narrative rationale or prose color this contract intentionally omits.

# Spielberg

## Why

This is a personal pain and a personal vision. Kamal films his own builds by hand. He starts and stops every shot, stops working to change a lens or zoom (so he rarely does), and afterwards hunts for clips across four phones and a screen recording. Spielberg gives an AI cameraman agent hands and eyes. It is an MCP capability layer: a hub on the Linux machine plus camera-node apps on the phones. With it the agent runs a multi-angle shoot while Kamal keeps building, and the editors get one self-describing folder per session. It supplies the controls only, not the agent's judgment.

## Capabilities

- **CAP-1: Discover**
  - **intent:** The agent can list connected devices and the capabilities each one really has: lenses, zoom range, resolutions and fps.
  - **success:** Each phone reports only lenses and modes it can actually use, and every reported option works when the agent selects it (CAP-3).
- **CAP-2: Health**
  - **intent:** The agent can read each device's battery, free storage, temperature, connection state and iOS signing expiry.
  - **success:** Before and during a session the agent is warned about low battery, low storage, or an iOS app that will expire within the session's window. No shoot is lost to any of these without a warning first.
- **CAP-3: Configure**
  - **intent:** The agent can set lens, zoom, resolution and fps on any phone, and lock its focus, exposure and white balance, including while it records.
  - **success:** The agent changes lens or zoom on a recording phone mid-shoot. The user does not stop work, and the clip keeps going.
- **CAP-4: See**
  - **intent:** The agent can grab a low-res snapshot from any camera to check framing.
  - **success:** A snapshot from any phone, recording or idle, reaches the agent without interrupting a recording.
- **CAP-5: Session**
  - **intent:** The agent can create a session in a folder of its choosing, start and stop recording on any subset of cameras, and add timestamped markers.
  - **success:** The agent records a shot on a chosen subset of phones, and its markers appear in the manifest at the correct times.
- **CAP-6: Manual control**
  - **intent:** The user can start, pause and end the whole shoot from a USB macro keypad, and the agent is told about every press.
  - **success:** A whole session runs from keypad buttons alone. A keypad pause stops every device and holds against agent commands until the user resumes.
- **CAP-7: Screen recording**
  - **intent:** The user can switch recording of the main monitor on and off with a dedicated keypad button; the agent is told about every change.
  - **success:** The toggle starts and stops screen recording with no dialog or other interaction, and the agent cannot start it.
- **CAP-8: Collect**
  - **intent:** At the end of a session, the full-quality files from every phone and the screen land in the session folder, together with a `manifest.json` that lists devices, settings, ordered segments, start times, clock offsets and markers.
  - **success:** Each session ends as one folder holding every clip and a manifest, with no manual file hunting.
- **CAP-9: Sync** *(simplified 2026-11-28 by Kamal: hub-time start/stop only, no phone clock sync; alignment via the editor's audio sync)*
  - **intent:** The editors can line up all angles, the screen included, from the manifest timestamps and the scratch audio.
  - **success:** Across a 3–4 hour session, every angle lines up in the edit within one frame (about 33 ms at 30 fps) at any point.

## Constraints

- The agent connects over MCP. The hub and MCP server run on the Linux machine: Ubuntu 24.04, GNOME 46, Wayland. There is no Raspberry Pi.
- The device fleet is fixed at four phones; the roles are in `device-fleet.md`. The iPhone 17 is the main camera and records the master audio from a DJI-style wireless mic. Every phone records scratch audio.
- The camera apps are native on each platform. The iOS app uses Swift and AVFoundation, is built on Linux with xtool, and is signed with a free Apple ID. The Android app uses Kotlin with Camera2/CameraX. Details are in `stack.md`.
- Full-quality video stays on the phones during a shoot. Only snapshots, status and control messages travel over Wi-Fi.
- Recording is selective record-all: every live camera records continuously, and the editors decide the cuts later.
- 4K is the target on every phone. A phone records lower only if it cannot do 4K.
- A session runs 3–4 hours, pauses included.
- The iOS app must stay in the foreground with the screen awake, because iOS stops camera capture when the app goes to the background or the screen locks.
- Free Apple ID limits: the app expires 7 days after install, a device holds at most 3 sideloaded apps, and installs go over USB.
- Recordings are split into segments. Pausing ends a segment and resuming starts a new one. Android caps a single file at about 2–4 GB. The manifest lists segments in order.
- The keypad always overrides the agent. Screen recording is controlled only from the keypad.
- Phones run on charging cables. The user watches for overheating and pauses from the keypad; v1 has no automatic thermal management.

## Non-goals

- The agent's judgment: shot selection, camera placement advice, what to log.
- Editing of any kind.
- Live switching or a live programme cut.
- Raspberry Pi hardware.
- Supporting other people's phones, or a public release.
- Automatic thermal management, such as stepping down resolution when a phone gets hot.

## Success signal

- A 3–4 hour build is recorded on all four phones plus the screen. It is run from the keypad, and the user touches no phone between setup and teardown. It ends as one folder of clips plus a manifest, and every angle lines up within one frame.

## Assumptions

- The custom Android app is not bound by the 4K time caps in stock camera apps (Samsung's is 10 minutes). Unverified; the first Android build will show.
- The iPhone 11 can record for 3–4 hours on a cable. A 35-minute test by the user ran cleanly; longer runs are unconfirmed.

## Open Questions

Both are deferred to the first Android build. Its probe reports each phone's model and usable lenses. Neither blocks other work.

- Which exact Redmi and Samsung models are they? The model decides which lenses an app can reach.
- If the Redmi or Samsung hides its second lens from apps, is digital zoom/crop acceptable for CAP-3 on that phone?
