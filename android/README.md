# Spielberg Android node

A small Kotlin app that makes an old Android phone a Spielberg camera. It speaks the same
`protocol/` (v1.2) as the iOS app: hello + capabilities, `camera.configure` (format, zoom,
exposure and white-balance locks), `record.start`/`record.stop` with part events, snapshots,
monitor previews, `session.status` and resumable uploads (`collect.request`).

Built for the Realme 2 (RMX1805, Android 9) and the Galaxy J6 (Android 10): single usable
lens, 1080p30 H.264 + AAC, digital zoom only.

## Build and install

```
cd android
./gradlew assembleDebug                      # JDK 17+, Android SDK at ~/Android/Sdk
adb install -r -g app/build/outputs/apk/debug/app-debug.apk
```

The SDK came from Google's command-line tools (`~/Android/Sdk`: platform-tools,
platforms/android-37.0, build-tools 37.0.0). USB access needs the udev rule in
`/etc/udev/rules.d/51-android.rules` (vendor `22d9` Realme/OPPO, `04e8` Samsung).

## How it reaches the hub

- **USB (the Realme: its Wi-Fi/Bluetooth chip is dead).** The app connects to
  `ws://127.0.0.1:8765/node`; `adb reverse tcp:8765 tcp:8765` carries that to the hub. The hub
  keeps this alive by itself (`hub/spielberg/adapters/android_usb.py`): every 3 s it re-creates
  a missing reverse, restarts adb if a replug left it stuck on "no permissions", and wakes the
  phone and starts the app. Uploads also run over the cable (about 20 MB per 8 s clip).
- **Wi-Fi.** If loopback fails, the app uses the hub found by mDNS (`_spielberg._tcp`).

Label: from the model on first launch (`realme`, `samsung`, else the maker). Change it with
`adb shell am start -n com.backyardbotics.spielberg/.MainActivity --es label <name>`.

## Design notes

- **Camera1 API + MediaRecorder, on purpose.** These phones are camera2 LEGACY (a HAL1 shim).
  CameraX caps video at the screen size (720 px) while a preview runs, but HAL1 records
  1920x1080 next to a 1280x720 preview, as the stock camera does. The Qualcomm HAL needs the
  preview surface passed to `MediaRecorder.setPreviewDisplay`, or `start()` fails with -19.
- Snapshots and monitor previews are the TextureView's bitmap, so they never touch the recording.
- Files: `Android/data/com.backyardbotics.spielberg/files/<session_id>/<filename>` on internal
  storage. The hub names them `.mov`; the content is MP4 (H.264 + AAC), which every editor reads.
- Recording is about 20 Mbit/s, so MediaRecorder's 4 GB file cap is reached after about 27
  minutes: fine for short shots, splitting is Story 4.4.

## Verified on the Realme 2 (2026-11-29)

- Joins over USB; capability report: 1920x1080 / 1280x720 / 720x480 at 30 fps H.264, zoom 1-4x,
  locks exposure + white balance.
- Session: 1080p H.264 + AAC clip, collected over USB, SHA-256 verified by the hub.
- Snapshots idle, recording, and after a 2x zoom mid-recording; the clip stayed continuous (10.2 s).
- Pulling the tunnel (`adb reverse --remove-all`): the hub restored it and the phone rejoined.

## Left plugged in at its spot (verified on the Realme, 2026-11-29)

No one touches the phone; the hub keeps it going:

| What happens | Result |
|---|---|
| App reinstalled (closes it) | hub restarted it within seconds; phone rejoined |
| App force-stopped | hub restarted it within ~3 s; phone rejoined |
| Phone asleep, hub restarted | hub woke the screen, opened the app over the lock screen; phone rejoined |
| Replug left adb on "no permissions" | hub restarted adb (at most every 30 s) and re-created the reverse |

The app keeps the screen on only while a hub is connected or a clip records, and lets it time out
2 minutes after the hub goes away. One-time phone settings: screen lock None, "Stay awake" off,
battery optimisation off for Spielberg. Use a short, good data cable: a long one gave USB
`error -71` (the phone only charged).
