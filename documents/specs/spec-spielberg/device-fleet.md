# Device fleet

| Device | Role | Lenses | Known limits |
|---|---|---|---|
| iPhone 17 Pro (iPhone18,1, iOS 27.2; confirmed 2026-11-28) | Main camera; master audio from a DJI-style wireless mic | 48MP ultra-wide (0.5×), main (1×) and 4× tetraprism telephoto; 2× and 8× are optical-quality crops | Foreground only; 7-day signing; most likely to run hot as the main camera |
| iPhone 11 | Secondary angle | Main + ultra-wide | Foreground only; 7-day signing; 35 min on cable ran cleanly (user test, 2026-11-27) |
| Realme 2 (RMX1805, Android 9; the plan called it "Redmi") | Fixed wide angle, **USB-tethered** | Confirmed 2026-11-29: one usable lens (the second is a depth sensor), digital zoom 1-4x, records 1920x1080 30 fps H.264 + AAC via Camera1/MediaRecorder (CameraX caps at 720p on this LEGACY HAL); exposure and white-balance locks | **Wi-Fi/Bluetooth chip dead** (driver: No such device), so it runs over USB with adb reverse; the SD card throws I/O errors (clips go to internal storage); 4 GB file cap is about 27 min at 20 Mbit/s |
| Samsung Galaxy J6 (2018, SM-J600x; per Kamal 2026-11-29) | Secondary angle, likely a fixed wide (e.g. overhead) | Expected (to confirm in the 3.1 probe): a single 13 MP rear lens, so zoom is digital crop only; video max 1080p30, no 4K; Exynos 7870, probably H.264 only (no HEVC encode); camera2 level likely LEGACY/LIMITED; ships Android 8, upgradable to 10 (needs ≥ 9 for minSdk 28) | File cap about 2–4 GB |
| IP camera (ONVIF_ICAMERA MCL12D2_AF, PoE; label `ipcam`; 2026-11-29) | Overhead / zoom angle, recorded by the hub | One motorised zoom lens: measured about 12x optical (the "36x" label includes digital), wide to tele in about 5 s; no zoom position feedback, so the hub times the motor from the wide end stop | Set to 2560x1440 H.265 30 fps, keyframe 1 s, 6 Mbit/s cap; OSD off. ONVIF accepts any password; no audio used (G.711 only) |
| Logitech C920 HD Pro (046d:0892; label `webcam`; 2026-11-29) | Fixed wide room angle, recorded by the hub | Digital zoom 1-5x; focus lock | MJPEG 1080p30 over USB, encoded by the hub to H.264 12 Mbit/s on the GPU; the hub sets 50 Hz anti-flicker and a fixed 30 fps on every start |
| Linux machine (Ubuntu 24.04, GNOME 46, Wayland, AMD RX 6650 XT) | Hub, MCP server, screen recording, keypad | — | Mutter ScreenCast route proven; GlobalShortcuts portal unavailable |
| USB macro keypad (CH57x/CH552 class) | Start, pause/resume, end, screen-recording toggle | — | Program once (EEPROM wear) |

Only the iPhone 17 Pro has a telephoto lens (4×), confirmed on 2026-11-28; the other phones have none confirmed. "Optical zoom" means switching lenses plus a sensor crop.
