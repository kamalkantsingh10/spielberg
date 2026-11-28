# Addendum: Spielberg

Supporting detail for the PRD and architecture work, kept here so the brief stays short.

## Draft architecture

```
[Cameraman agent] ──MCP──> [Hub on Linux machine]
                             ├─ MCP server
                             ├─ Screen recorder (main monitor, Wayland)
                             ├─ Session folders + manifest.json
                             └─ Local Wi-Fi ⇄ [Camera node app] × 4 phones
                                               (record locally, send snapshots,
                                                report health, upload files at end)
```

## Recording model: options considered

| | A. Live director | B. Selective record-all (chosen) |
|---|---|---|
| What is recorded | Only the active camera(s) | Every live camera records continuously |
| Agent's job | Cut live | Choose live subset, add markers |
| Risk | A bad cut loses footage forever | Storage use |
| Editors get | A rough cut | All angles plus a shot log |

Chosen: B — the agent picks which cameras are live for each shot.

## Build vs buy for the phone side

Existing remote-control camera apps (Blackmagic Camera, NDI-type apps, DroidCam, Larix) were considered. Decision: build my own node apps, for full control over lens, locks, health reporting and file collection. Cross-platform camera plugins rarely expose lens selection or manual locks, so the camera code is native on each platform.

## iOS signing (free Apple account)

| | Free Apple ID | Paid ($99/yr) |
|---|---|---|
| App lifetime on device | 7 days, then it won't launch | 1 year |
| Sideloaded apps per device | 3 | Unlimited |
| Upkeep | Re-sign weekly (xtool, or SideStore on-device) | Re-sign yearly |

xtool builds SwiftPM-based apps from Linux; the UI is written in SwiftUI code. Check the current xtool and SideStore docs before committing to this approach.

## Device fleet

| Device | Role | Notes |
|---|---|---|
| iPhone 17 | Main camera, master audio (DJI-style mic) | Main + ultra-wide; "2x" is a sensor crop |
| iPhone 11 | Secondary | Main + ultra-wide |
| Redmi (2 lenses) | Secondary | Second lens may be depth/macro; unverified whether Camera2 exposes it |
| Samsung (2 lenses) | Secondary | Same caveat as Redmi |
| Linux machine | Hub + screen recording | Wayland |

## Sync approach

Synchronised start timestamps from the hub, plus scratch audio on every phone so editors can sync by waveform against the master track.

## Keypad control

- USB macro keypad on the Linux machine with start / pause / end buttons, plus a screen-recording toggle.
- Whether the screen is recorded is decided only on the keypad; the agent cannot start screen recording, but is told when it starts or stops.
- The keypad always overrides the agent: a pause holds until I resume. The agent is notified of every press.
- Pause will likely be implemented by ending the current segment on every device and starting a new one on resume; the manifest lists segments in order.
- On Wayland, global hotkeys are not available to normal apps, so the hub probably reads the keypad directly as an input device (evdev), which needs input-group permissions.

## Long-session budget

Typical session: 3–4 hours including pauses. Rough planning figure: 4K at 30 fps is about 20–25 GB per hour per phone, so storage, heat and continuous power (chargers or power banks on the stands) must be planned per device.
