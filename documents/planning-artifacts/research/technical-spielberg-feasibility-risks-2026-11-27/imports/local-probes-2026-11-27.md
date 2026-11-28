# Local probes run on the target machine (2026-11-27)

Primary evidence from experiments on Kamal's Linux machine, run by the research lead. Publisher: local experiment. Accessed: 2026-11-27.

**Machine:** Ubuntu 24.04.5 LTS, GNOME Shell 46.0 (Wayland), xdg-desktop-portal 1.18.4, xdg-desktop-portal-gnome 46.2, AMD Radeon RX 6650 XT (Navi 23), gstreamer1.0-pipewire 1.0.5, gstreamer1.0-vaapi 1.24.2.

## P1: GlobalShortcuts portal is absent on this machine
- `/usr/share/xdg-desktop-portal/portals/gnome.portal` lists Access, Account, AppChooser, Background, Clipboard, DynamicLauncher, FileChooser, InputCapture, Lockdown, Print, RemoteDesktop, ScreenCast, Screenshot, Settings and Wallpaper. **There is no GlobalShortcuts.**
- `org.freedesktop.portal.ScreenCast` version = **5**. persist_mode needs v4 or later, so it is supported.

## P2: Direct Mutter ScreenCast API records the screen with no dialog
- An unsandboxed Python (Gio) script called `org.gnome.Mutter.ScreenCast.CreateSession`, then `Session.RecordMonitor("" = primary, cursor-mode=embedded)`, then `Session.Start`.
- `PipeWireStreamAdded` fired **0.01 s** after Start (node 73). No user interaction took place and no consent prompt blocked the call.
- `gst-launch-1.0 pipewiresrc path=73 ! videoconvert ! vah264enc ! h264parse ! mp4mux` ran for 4 s (stopped by SIGINT with -e). It wrote a valid MP4: h264, **3840x2160**, duration 1.73 s. Hardware VA-API encode works on this GPU.
- The clip came out shorter than the wall-clock run (1.73 s vs 4 s). The likely causes are pipeline startup and PipeWire sending damage-only frames on a static screen, which gives variable frame rate. This is unverified. A real recorder needs a constant-rate pipeline (e.g. a `videorate` element) and clock-stamped buffers.
- The test file was deleted after probing.

## P3: xtool release state (GitHub API)
- `gh api repos/xtool-org/xtool/releases`: 2.0.0-beta.2 (2026-11-25, prerelease), 2.0.0-beta.1 (2026-11-16, prerelease), **1.24.0 (2026-10-26, latest stable)**, 1.23.0 (2026-10-22).
- Repo: 16,095 stars, last push 2026-11-27, 129 open issues. Development is very active.

## P4: User field test, iPhone 11 recording endurance (reported by Kamal, 2026-11-27)
- The iPhone 11 recorded video continuously for **35 minutes with no problem** (no thermal stop or warning reported).
- Not yet known: which app (likely the stock Camera), resolution and fps, whether it was charging, case on or off, ambient temperature.
- This shows the iPhone 11 has no short 4K-style cap and can sustain at least 35 min. It does not show 3–4 h endurance.
