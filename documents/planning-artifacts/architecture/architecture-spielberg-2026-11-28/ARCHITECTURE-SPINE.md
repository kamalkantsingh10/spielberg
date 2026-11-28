---
name: 'spielberg'
type: architecture-spine
purpose: build-substrate
altitude: feature
paradigm: 'hub-and-spoke; hexagonal hub (ports and adapters), thin executor nodes'
scope: 'Spielberg v1: hub daemon on Linux, iOS camera node, Android camera node, hub-node wire protocol, session manifest'
status: final
created: '2026-11-28'
updated: '2026-11-28'
binds: [CAP-1, CAP-2, CAP-3, CAP-4, CAP-5, CAP-6, CAP-7, CAP-8, CAP-9]
sources:
  - ../../../specs/spec-spielberg/SPEC.md
companions:
  - ../../../specs/spec-spielberg/stack.md
  - ../../../specs/spec-spielberg/device-fleet.md
  - ../../research/technical-spielberg-feasibility-risks-2026-11-27/research.md
---

# Architecture Spine — Spielberg

## Design Paradigm

The system is **hub-and-spoke.** One hub daemon on the Linux machine is the only place where session logic lives. The four phones are **thin executor nodes**: they run commands and report facts, and they never decide session state.

The hub is **hexagonal** (ports and adapters):

| Layer | Directory | Holds |
| --- | --- | --- |
| Core | `hub/spielberg/core/` | Session state machine, precedence rules, live set, segment registry, clock model, health thresholds, event log, manifest model. No I/O. |
| Ports | `hub/spielberg/core/ports.py` | Interfaces the core calls or is called through: `NodeLink`, `ScreenRecorder`, `Keypad`, `Storage`, `Clock` |
| Adapters | `hub/spielberg/adapters/{mcp,nodes,keypad,screen,storage}/` | MCP server, WebSocket/HTTP node link, evdev keypad, Mutter+GStreamer recorder, filesystem and manifest serializer |

```mermaid
flowchart LR
  subgraph Hub["hub daemon (Python)"]
    MCP[adapters/mcp] --> CORE[core]
    KEY[adapters/keypad] --> CORE
    NODES[adapters/nodes] --> CORE
    CORE --> NODES
    CORE --> SCR[adapters/screen]
    CORE --> STO[adapters/storage]
  end
  PROTO[(protocol/ schemas + http.md)] -.defines.-> NODES
  PROTO -.defines.-> IOS[ios node]
  PROTO -.defines.-> AND[android node]
  IOS -- WebSocket + HTTP --> NODES
  AND -- WebSocket + HTTP --> NODES
  Agent[cameraman agent] -- MCP Streamable HTTP --> MCP
```

Adapters depend on core; core depends on nothing but `ports.py`. Nodes depend only on `protocol/`.

## Invariants & Rules

### AD-1 — The hub owns all session state [ADOPTED]

- **Binds:** CAP-5, CAP-6, CAP-7, CAP-8; hub core, both nodes
- **Prevents:** the session lifecycle, live set or pause logic being re-implemented differently in Swift, Kotlin and Python.
- **Rule:**
  - **State machine:** it lives only in `hub/spielberg/core`, with the states `idle → armed → recording ⇄ paused → ended → collecting → done`.
  - **Live set:** the set of cameras that record while the session is `recording` is core state. Only the agent's `start_recording` / `stop_recording` and keypad start change it. An empty live set is legal: the session stays `recording`, and the screen and markers continue.
  - **Multi-device commands** are not atomic. They return a result per device, `[{device, ok | error}]`.
  - **Nodes** hold no session state beyond what they are recording right now (AD-13).

### AD-2 — Keypad precedence and screen recording are enforced in the core

- **Binds:** CAP-6, CAP-7; FR10–FR13
- **Prevents:** the agent racing or overriding the user, screen recording becoming agent-startable, and keypad-only sessions being impossible.
- **Rule:**
  - **Pause:** a keypad pause sets a core-held `user_hold`. While it's set, any agent command that would start or resume recording fails with `USER_PAUSED`, and only a keypad resume clears it. A resume restores the live set from before the pause. The agent's `end_session` is allowed while paused, because it records nothing.
  - **Start:** in `idle`, a keypad start creates a session in `default_session_dir` from `hub.toml`, makes every connected camera live, and starts recording. In `armed`, it starts the armed live set, or every camera if the agent set none. In any other state, the press is only logged.
  - **Screen:** the screen is a pseudo-device, `label=screen`. Its `screen_on` flag is toggled only by the keypad; no MCP tool or wire message reaches it. It records only while the session is `recording`: pause and end stop it, and resume restarts it if `screen_on` is set.
  - **Collection:** `ended` moves to `collecting` automatically (`auto_collect`, default true). `collect_files` stays available as the agent's manual trigger and retry.
  - **Events:** every press, with each of the four buttons as its own event type, and every screen-state change is appended to the event log (AD-11).

### AD-3 — One daemon, two listeners

- **Binds:** all
- **Prevents:** recording, the keypad or collection dying when the agent disconnects, and split-brain between several hub processes.
- **Rule:**
  - **Process:** a single long-running process, run as a `systemd --user` service ordered `After=graphical-session.target` (it needs the session D-Bus and Wayland).
  - **MCP:** served over Streamable HTTP (MCP spec 2026-07-28), bound to `127.0.0.1`. There is no transport session state, so cursors such as `since_seq` travel in tool arguments.
  - **Node link:** served on a fixed LAN port set in `hub.toml` (opened in ufw).
  - **Discovery:** the hub advertises `_spielberg._tcp` over mDNS.

### AD-4 — Phones are clients only; HTTP contract is normative

- **Binds:** both nodes, `adapters/nodes`, CAP-4, CAP-8
- **Prevents:** running servers on iOS, and the iOS and Android uploaders building incompatible upload, resume or snapshot paths.
- **Rule:**
  - **Connection:** each node finds the hub by mDNS and opens one WebSocket. Commands and their replies (correlated by `id`) and node events travel over it as JSON text frames. Nodes never listen on a port.
  - **Binaries:** these go over HTTP, as defined in `protocol/http.md`:
    - files: `PUT /sessions/{session_id}/files/{filename}`, resumable with `Content-Range`; `HEAD` on the same path returns the committed byte count
    - snapshots: `PUT /snapshots/{request_id}`
  - **Completion:** a file is collected when the hub has verified its size and the SHA-256 sent in `file.complete`.
  - **Other routes:** a file that reaches the session folder another way, such as a USB copy, is adopted once its hash matches.
  - **Deletion:** nodes never delete recordings in v1.
  - **Permissions:** iOS declares `NSLocalNetworkUsageDescription` plus `NSBonjourServices: [_spielberg._tcp]` in `xtool.yml`. Android requests `ACCESS_LOCAL_NETWORK` where its targetSdk requires it. A node shows a visible state when permission is denied.

### AD-5 — `protocol/` is the single source of truth for the wire and the manifest

- **Binds:** hub, iOS node, Android node, CAP-8
- **Prevents:** three hand-written, slowly drifting message formats, and a manifest whose shape depends on which component wrote a field.
- **Rule:**
  - **Schemas:** every hub-node message and `manifest.json` has a JSON Schema in `protocol/`; the HTTP contract is in `protocol/http.md`.
  - **Envelope:** every message carries `v` (protocol version), `type` and `id`.
  - **Changes:** a message change is made in `protocol/` first, in the same change as every implementation it affects.
  - **Handshake:** the first frame is `hello {v, node_id, label, app_version, recording_state}`. Either side rejects an unsupported major version with `UNSUPPORTED`, and the hub logs that as an event.

### AD-6 — The core is the only author of `manifest.json`

- **Binds:** CAP-5, CAP-8, CAP-9
- **Prevents:** two writers clobbering the manifest, and a crash leaving no record of a 4-hour shoot.
- **Rule:**
  - **Author:** node facts (segment and part events, timestamps, offset samples, `settings.changed`) flow into the core through `NodeLink`, and only the core's manifest model holds them.
  - **Serializer:** the storage adapter only serializes that model. It validates against `protocol/manifest.schema.json`, then replaces the file atomically (write to a temp file, then `rename`), so the manifest is valid on disk at every moment.

### AD-7 — One session timebase: hub monotonic nanoseconds

> **Amended 2026-11-28 (Kamal):**
> - **No phone clock sync.** A clip's times are the hub `hub_ns` (and wall clock) at which the node's `part.started` and `part.ended` arrive.
> - **Device timestamps:** device ns may still be sent, but they are optional and stored raw, never converted.
> - **What this replaces:** the device-clock, sampling and conversion rules below no longer apply.

- **Binds:** CAP-9, CAP-5 (markers), CAP-8
- **Prevents:** iOS and Android stamping in different clocks or at different moments and missing the 33 ms budget while both "comply".
- **Rule:**
  - **Timebase:** the hub's `CLOCK_MONOTONIC` in nanoseconds (`hub_ns`, int64). Wall-clock ISO-8601 appears only as a single session-start annotation.
  - **Device clock:** each node declares one `device_clock` in its capability report. On iOS it is host time (the capture session clock converted with `CMSyncConvertTime`). On Android it is `elapsedRealtimeNanos`; if the camera's timestamp source isn't `REALTIME`, sync is reported as degraded. Every `clock.sample` and every `*_device_ns` uses that one clock.
  - **Sampling:** nodes run NTP-style offset estimation against the hub at session start and at a fixed interval, and report every sample.
  - **Part times:** `start_device_ns` and `end_device_ns` are the presentation timestamps of the part's first and last written video frames, never a callback or command time.
  - **Conversion:** only the hub converts to `*_hub_ns`, from the nearest offset samples on either side. The raw values are kept.
  - **Screen:** the screen pipeline runs on a monotonic GStreamer clock, and the adapter records each part's base time.

### AD-8 — Segments are session-wide and hub-numbered; parts are node-split

> **Amended 2026-11-28 (Kamal):**
> - **Clip names:** the agent names every shot (`start_recording(devices, name, duration_s?)`). The hub assigns the session-unique file name `<name>_<label>_<NN>.mov`, and a node split appends `_p2`.
> - **Segment index:** still kept in the manifest, but no longer used in file names.
> - **`clips.csv`:** written next to `manifest.json` for the editor.

- **Binds:** CAP-5, CAP-6, CAP-8; NFR10
- **Prevents:** pause/resume, file caps, reconfiguration and the screen recorder each inventing their own splitting and naming.
- **Rule:**
  - **Segment:** the interval between a start or resume and a pause or end. The hub assigns the index, and it is shared by all devices and the screen. A camera going live or stopping mid-segment doesn't change the index; that camera just has parts covering part of the segment.
  - **Parts:** a node may start a new part within a segment, and reports the reason (`file_cap` or `reconfigure`).
  - **Naming:** files are named `<label>_s<NNN>_p<NN>.<ext>`.
  - **Manifest:** lists segment → parts in order, with the start and end `hub_ns` of each part.

### AD-9 — Nodes report only what really works; settings rules are uniform

- **Binds:** CAP-1, CAP-3; FR1, FR4, FR5; spec audio constraints
- **Prevents:** the hub assuming lenses, locks or mics that a phone hides, nodes silently substituting settings, and the iOS and Android nodes handling mid-recording changes differently.
- **Rule:**
  - **Capability report:** on connect, a node probes its hardware and reports lenses, zoom range, formats, fps, locks, `audio_inputs`, `device_clock`, timestamp source and model. The hub never infers capabilities.
  - **Out of range:** a request outside the report, or a lock that fails, returns `UNSUPPORTED`, never a silent substitute.
  - **Defaults:** at `create_session` the hub sends an explicit `camera.configure` to every node: 3840×2160 at 30 fps HEVC, or the highest format the node reports.
  - **Changes while recording:**
    - Lens, zoom and locks never stop the recording; a node may start a new part to apply them (reason `reconfigure`).
    - Resolution, fps and codec changes return `INVALID_STATE`.
    - Every applied change becomes a timestamped `settings.changed` fact.
  - **Audio:** every part carries audio. The manifest marks one device's audio as `master` (default `iphone17`). The active audio route is part of the health report, and a route change is a health warning.

### AD-10 — One error shape everywhere

- **Binds:** all MCP tools, all wire replies
- **Prevents:** the agent having to parse different error formats per device or tool.
- **Rule:**
  - Errors are `{code, message, device?}`, with `code` in UPPER_SNAKE.
  - The codes are `USER_PAUSED`, `UNSUPPORTED`, `DEVICE_OFFLINE`, `INVALID_STATE`, `STORAGE_LOW`, `BATTERY_LOW`, `SIGNING_EXPIRING` and `PERMISSION_DENIED`.
  - New codes are added in `protocol/` (AD-5).

### AD-11 — Events and health warnings come from the core, through a pollable log

- **Binds:** CAP-2, CAP-6, CAP-7; FR3, FR12
- **Prevents:** keypad presses and warnings being lost on MCP clients without notification support, and double or missing warnings from thresholds that live in two places.
- **Rule:**
  - **Event log:** the core appends every event to an ordered log with a monotonically increasing `seq`. The MCP tool `get_events(since_seq)` is the guaranteed delivery path. Notifications only ride along with an in-flight response.
  - **Health values:** nodes report raw values only: `battery_pct`, `charging`, `free_bytes`, `thermal_state`, `audio_route`, and `signing_expires_at` (from the provisioning profile, or install date + 7 days).
  - **Thresholds:** the core alone evaluates the thresholds in `hub.toml` against `planned_duration_s`, which `create_session` takes (default 4 h). It checks at create, at start and periodically, covering each phone's storage against estimated bitrate × remaining time, signing expiry inside the window, battery that is low and not charging, and the hub's own session disk.

### AD-12 — Device identity is a persisted node ID plus a label

- **Binds:** CAP-1, CAP-8
- **Prevents:** reinstalls (iOS weekly re-sign) or renames scrambling which files belong to which device.
- **Rule:**
  - Each app generates a UUID `node_id` on first launch and persists it, along with a user-set `label` (`iphone17`, `iphone11`, `redmi` or `samsung`).
  - The manifest and the hub key devices on `node_id`. File names use `label`.

### AD-13 — Recording survives the link and the hub

- **Binds:** both nodes, hub core, CAP-2, CAP-5
- **Prevents:** a Wi-Fi blip or a hub restart stopping every phone, and the iOS and Android nodes choosing opposite behaviour on disconnect.
- **Rule:**
  - **Link loss:** a node that loses the hub keeps its current recording state and keeps reconnecting. It never stops recording because the link dropped.
  - **Reconnect:** the node's `hello` reports `{session_id, recording, segment_index, part}`, and the hub reconciles from that.
  - **Hub restart:** on startup, the hub reloads any session whose manifest isn't `done` and resumes its state. It never orders a stop because it lost its own state.
  - **Heartbeat:** a missed heartbeat (interval in `hub.toml`) emits `DEVICE_OFFLINE`.
  - **iOS:** the node disables the idle timer while connected or uploading, and collects files in the foreground only.

## Consistency Conventions

| Concern | Convention |
| --- | --- |
| MCP tool names | snake_case verb-first: `list_devices`, `get_status`, `configure_camera`, `get_snapshot`, `create_session`, `start_recording`, `stop_recording`, `add_marker`, `end_session`, `collect_files`, `get_events` |
| Wire message types | dotted lower-case, `noun.verb`: `camera.configure`, `record.start`, `segment.started`, `part.started`, `file.complete`, `clock.sample`, `health.report`, `settings.changed` |
| JSON fields | snake_case; times as `*_hub_ns` / `*_device_ns` (int64); durations in ns; sizes in bytes |
| IDs | `session_id` = `YYYYMMDD-HHMMSS` of the hub at creation; `node_id` UUIDv4; `seq` int64; `request_id` UUIDv4 |
| Session folder | `<chosen dir>/<session_id>/` containing `manifest.json` and all clip files, flat |
| Logging | structured JSON lines on the hub (journald); nodes log locally and ship nothing during a shoot |
| Config | hub: `~/.config/spielberg/hub.toml` (port, `default_session_dir`, thresholds, heartbeat, `auto_collect`); nodes store only `node_id` and `label` |

## Stack

| Name | Version |
| --- | --- |
| Python (hub) | 3.12 (Ubuntu 24.04 system) |
| mcp (Python SDK), MCP spec | 2.3.x, spec 2026-07-28 |
| evdev (python-evdev) | 2.0.x |
| PyGObject + GStreamer (system) | GStreamer 1.24 |
| Swift toolchain | 6.3+ |
| xtool | 1.24.x |
| iOS deployment target | 17.0 |
| Android Gradle Plugin / Gradle / Kotlin | 9.2.x / 9.x / 2.3.x (built-in Kotlin, no separate kotlin-android plugin) |
| CameraX / Camera2 | CameraX 1.6.x |
| Android minSdk | 28 |
| JDK | 21 |

## Structural Seed

```text
spielberg/
  protocol/          # messages/*.schema.json, manifest.schema.json, errors.json, http.md
  hub/               # Python package, uv project
    spielberg/core/      # state machine, precedence, live set, segments, clock, health, events, manifest model
    spielberg/adapters/  # mcp/, nodes/, keypad/, screen/, storage/
    systemd/             # spielberg-hub.service (user unit)
  ios/               # SwiftPM app built with xtool (xtool.yml, Sources/)
  android/           # Gradle Kotlin app
  documents/         # planning artifacts (existing)
```

```mermaid
flowchart TB
  subgraph LAN["home Wi-Fi"]
    subgraph PC["Linux machine — Ubuntu 24.04, GNOME 46"]
      AG[cameraman agent] -->|MCP http://127.0.0.1| HUB[spielberg-hub systemd --user]
      KP[USB keypad] -->|evdev grab| HUB
      HUB -->|D-Bus Mutter ScreenCast + GStreamer| MON[main monitor]
      HUB --> FS[(session folder)]
    end
    I17[iPhone 17 node] -->|WS + HTTP PUT| HUB
    I11[iPhone 11 node] -->|WS + HTTP PUT| HUB
    RM[Redmi node] -->|WS + HTTP PUT| HUB
    SG[Samsung node] -->|WS + HTTP PUT| HUB
  end
  DEV[dev install] -.xtool over USB.-> I17
  DEV -.xtool over USB.-> I11
  DEV -.adb.-> RM
  DEV -.adb.-> SG
```

```mermaid
stateDiagram-v2
  [*] --> idle
  idle --> armed: create_session
  idle --> recording: keypad start (auto-creates session)
  armed --> recording: start (agent or keypad)
  recording --> paused: keypad pause (user_hold)
  paused --> recording: keypad resume
  recording --> ended: end (agent or keypad)
  paused --> ended: end (agent or keypad)
  ended --> collecting: auto_collect or collect_files
  collecting --> done
```

## Capability → Architecture Map

| Capability / Area | Lives in | Governed by |
| --- | --- | --- |
| CAP-1 Discover | node capability probe → `adapters/nodes` → `list_devices` | AD-9, AD-12 |
| CAP-2 Health | node raw `health.report` → core thresholds → `get_status`, `get_events` | AD-10, AD-11, AD-13 |
| CAP-3 Configure | `configure_camera` → core → `camera.configure` | AD-9, AD-10 |
| CAP-4 See | `get_snapshot` → node → `PUT /snapshots/{request_id}` | AD-4 |
| CAP-5 Session | core state machine + live set; `create_session`, `start_recording`, `add_marker` | AD-1, AD-7, AD-8 |
| CAP-6 Manual control | `adapters/keypad` → core `user_hold` | AD-2, AD-11 |
| CAP-7 Screen recording | `adapters/keypad` → core `screen_on` → `adapters/screen` | AD-2, AD-7, AD-8 |
| CAP-8 Collect | resumable `PUT` + `file.complete` → `adapters/storage`; core manifest | AD-4, AD-6, AD-8, AD-12 |
| CAP-9 Sync | `device_clock` samples → core clock model → manifest `hub_ns` | AD-7, AD-8 |

## Deferred

- **Android recording API** (CameraX `Recorder` vs Camera2 + `MediaRecorder.setNextOutputFile`): only the Android node is affected, and it must still satisfy AD-7 to AD-9. The first Android story decides after probing the phones.
- **Codec bitrates, snapshot resolution, clock re-sync and heartbeat intervals, health thresholds:** tunables in `hub.toml` and the node defaults, set by the first builds.
- **mDNS library on each platform:** a local choice; the service type `_spielberg._tcp` is fixed.
- **iOS weekly re-sign automation:** an operational script, outside the runtime architecture.
- **Editor-side tooling** (CFR conform, chunked re-sync): the manifest carries the data (AD-7, AD-8), and editing is a spec non-goal.
- **Node UI beyond the recording screen and the permission-denied state:** owned by each app.
- **Test strategy:** chosen per epic. The hub core is pure, so it's unit-testable without devices.
- **Screen recording through lock and blanking:** first-build check (stack.md).
- **Running without a graphical login** (lingering): not supported in v1, because the hub needs the session D-Bus and Wayland.
- **Node authentication:** v1 assumes a trusted home LAN [ASSUMPTION]. Revisit if the hub is ever reachable beyond the LAN.
- **iOS deployment target 17.0 and Android minSdk 28** [ASSUMPTION]: the OS versions on the phones are unknown. Lower these if a phone can't meet them.
- **The hub reaches GStreamer and Gio through system PyGObject** (a uv venv with system site-packages) [ASSUMPTION].
