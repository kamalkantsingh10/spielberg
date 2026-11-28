---
title: "Product Brief: Spielberg"
status: approved
created: 2026-11-27
updated: 2026-11-27
---

# Product Brief: Spielberg

## Executive Summary

Spielberg gives an AI cameraman agent hands and eyes. It is a capability layer — an MCP server and hub on my Linux machine, plus small camera-node apps on my phones — that lets an agent run a multi-angle shoot of my builds: pick which cameras are live, switch lenses and zoom, check framing, and drop everything into one well-organised folder for the editing team.

Today I film builds by hand: I start and stop every shot, interrupt work to change a lens or zoom, and then hunt down files across four phones. Spielberg removes me from the camera loop so I can keep building while the footage takes care of itself.

This is a personal tool. It is not the agent's brain, and it is not an editor — it is the set of controls that a cameraman agent, and the editors downstream, can depend on.

## The Problem

- **Recording each shot by hand is too time-consuming.** Every start, stop and re-frame interrupts the build.
- **Changing lens or zoom means stopping work.** So in practice I rarely do it, and the footage is flatter than it could be.
- **File management is a mess.** Clips are scattered across an iPhone 17, an iPhone 11, a Redmi and a Samsung, plus a screen recording, with no consistent place, naming or record of what was shot when.

## The Solution

A cameraman agent connects to Spielberg over MCP and gets a small, reliable set of capabilities:

| Capability | What it provides |
|---|---|
| **Discover** | List devices and their real capabilities (lenses, zoom range, resolutions, fps) |
| **Health** | Read battery, free storage, temperature, connection and iOS signing expiry per device |
| **Configure** | Set lens, zoom, resolution/fps; lock focus, exposure and white balance |
| **See** | Grab a low-res snapshot from any camera to check framing |
| **Session** | Create a session in a folder of its choosing; start/stop recording on any subset of cameras; add timestamped markers. Screen recording is not agent-controlled (see Manual control) |
| **Collect** | Pull full-quality files from the phones into the session folder, with a `manifest.json` describing devices, settings, start times and markers |
| **Manual control** | I start, pause or end recording from a small USB macro keypad, and a keypad button decides whether screen recording runs; the keypad always overrides the agent, and the agent is notified of each press |
| **Sync** | Synchronised start timestamps; every phone records scratch audio for waveform sync |

How it records:

- **Selective record-all.** For each shot, the agent decides which cameras are live; every live camera records continuously. Cuts are decided later by the editors, not live.
- **Full quality stays on the phone.** Only snapshots and status travel over Wi-Fi during the shoot; files are collected at the end.
- **4K on every phone** is the target (YouTube output, and room for editors to crop to tighter 1080p framings); a phone drops lower only if it cannot record 4K at all.
- **iPhone 17 is the main camera** and carries a cheap DJI-style wireless mic as the master audio track.
- **Screen recording** of the main monitor runs on the Linux machine (Wayland), switched on and off only from the keypad.

## Who This Serves

- **Me (Kamal)** — I build, the agent directs, I never touch a phone mid-build.
- **The cameraman agent** — the direct consumer of the MCP methods. It needs honest capability reports and clear errors, not magic.
- **The editing team** — receives one self-describing folder per session.

## Success Criteria

- A 3–4 hour build session (including pauses) is recorded with four phones plus the screen, and I touch a phone zero times between setup and teardown.
- I can start, pause and end the whole shoot from a keypad button, with no screen or phone interaction.
- The agent can change lens/zoom on any phone mid-shoot without me stopping work.
- Every session ends as one folder, in the location the agent chose, containing all clips plus a manifest — no manual file hunting.
- All angles (four phones plus the screen) line up in the edit to within one frame (~33 ms at 30 fps), using manifest timestamps and scratch audio.
- No shoot is lost to a dead battery, full storage or an expired iOS app without a warning first.

## Scope

**In (v1)**
- MCP server + hub on the Linux machine
- Native camera-node apps: iOS (Swift/AVFoundation, built on Linux with xtool, free Apple account) and Android (Kotlin/Camera2 or CameraX)
- Screen recording of the main monitor (Wayland)
- Session folders, manifest, file collection, sync support
- Start / pause / end, and screen recording on/off, from a USB macro keypad
- The four phones I own

**Out**
- The cameraman agent's judgment: shot selection, camera-placement advice, what to log
- Editing of any kind
- Live switching / a live programme cut
- Raspberry Pi hardware
- Supporting other people's phones or a public release

## Risks and Unknowns

- **7-day iOS signing.** With a free Apple account, the iOS apps stop launching about 7 days after install. Mitigation: weekly re-install via xtool (or SideStore), and signing expiry reported by the Health capability (`get_status`) so the agent warns before a shoot.
- **xtool + AVFoundation is unproven for this use.** Validate early with a hello-world camera build.
- **Android lens access varies by brand.** The Redmi's and Samsung's second lenses may not be exposed to third-party apps, or may be depth/macro sensors rather than zoom. Test what each phone actually exposes before designing around it.
- **"Optical zoom" is mostly lens switching plus sensor crop.** None of the four phones is confirmed to have a telephoto lens.
- **Wayland screen capture** goes through the desktop portal, which normally asks for permission; unattended start/stop still needs verifying.
- **Heat, battery and storage on long shoots.** Phones run hot, drain and fill up during multi-hour recordings. Mitigation: phones stay on charging cables, and I watch for overheating myself and hit pause on the keypad. No automatic thermal management in v1; Health just reports what it can.
- **Screen recording has no camera audio to sync against.** It needs its own sync aid (a mic/system audio track, or a sync beep/flash at session start) to meet the one-frame target.
- **Pause across phones.** Phones generally cannot pause one file, so a pause likely ends a segment and resume starts a new one; the manifest must stitch segments in order.
- **Keypad on Wayland.** Wayland blocks global hotkeys for normal apps; the hub will probably read the keypad directly as an input device (needs input permissions).

## Vision

A rig I set up in five minutes and then forget about. Over time, the same capability layer could take more devices (a webcam, an action camera) and let the agent do more — but the first win is simply: I build, Spielberg films.
