# Device fleet

| Device | Role | Lenses | Known limits |
|---|---|---|---|
| iPhone 17 | Main camera; master audio from a DJI-style wireless mic | Main + ultra-wide; "2x" is a sensor crop | Foreground only; 7-day signing; most likely to run hot as the main camera |
| iPhone 11 | Secondary angle | Main + ultra-wide | Foreground only; 7-day signing; 35 min on cable ran cleanly (user test, 2026-11-27) |
| Redmi (model TBD, 2 lenses) | Secondary angle | The second lens may be depth/macro, and may be hidden from third-party apps | Lens access unknown until probed; file cap about 2–4 GB |
| Samsung (model TBD, 2 lenses) | Secondary angle | Same caveat as the Redmi; A/M series often block the ultra-wide | Stock-app 4K cap of 10 min (may not apply to a custom app); file cap about 2–4 GB |
| Linux machine (Ubuntu 24.04, GNOME 46, Wayland, AMD RX 6650 XT) | Hub, MCP server, screen recording, keypad | — | Mutter ScreenCast route proven; GlobalShortcuts portal unavailable |
| USB macro keypad (CH57x/CH552 class) | Start, pause/resume, end, screen-recording toggle | — | Program once (EEPROM wear) |

None of the phones is confirmed to have a telephoto lens. "Optical zoom" means switching lenses plus a sensor crop.
