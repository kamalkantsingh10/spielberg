# Spielberg

An MCP capability layer that lets an AI cameraman agent run a multi-camera shoot: 4 phones plus a screen recording.

Planning docs live in `documents/`. Start with `documents/specs/spec-spielberg/SPEC.md`.

## Prerequisites

### iOS camera app (built on Linux with xtool)

| # | Prerequisite | How |
|---|---|---|
| 1 | **usbmuxd + libimobiledevice** | `sudo apt install usbmuxd libimobiledevice-utils`: this is how the machine talks to the iPhone over USB. |
| 2 | **Swift 6.3+ via swiftly** | Install [swiftly](https://www.swift.org/install/linux/), then `swiftly install latest`. |
| 3 | **xtool AppImage 1.24.0** | Download it from [xtool releases](https://github.com/xtool-org/xtool/releases), `chmod +x` it, and put it on PATH as `xtool`. Stay on 1.24.0 and avoid the 2.0 betas. |
| 4 | **Xcode.xip** | Download it from [developer.apple.com/download/all](https://developer.apple.com/download/all/). It needs an Apple ID login and is about 3 GB. |
| 5 | **`xtool setup`** | Interactive: it asks for the Xcode.xip path and your Apple ID. |
| 6 | **iPhone on USB** | Plug the phone in and tap **Trust**. Turn on Developer Mode in Settings → Privacy & Security; the toggle may only appear after a dev tool has connected once. |

Check that it all works:

```bash
swift --version   # 6.3+
xtool --version   # 1.24.0
idevice_id -l     # lists the iPhone's UDID
```

Troubleshooting:
- **`xtool setup` fails with "Could not find executable 'swiftc'"**: the terminal was opened before swiftly was set up. Open a new one and rerun `xtool sdk install <path to Xcode.xip>`.
- **`Mux error (-8)` or `lockdown error -8` from `ideviceinfo` / usbmuxd logs**: try a different USB port. On this machine, changing the port fixed it.
- **Phone listed but pairing fails**: delete the stale record `/var/lib/lockdown/<UDID>.plist` with sudo, then replug the phone while it's unlocked and tap Trust.
- **No Developer Mode toggle on the iPhone**: it only appears after a dev tool tries to install an app. Run `xtool dev` once; the install fails, and then the toggle shows up in Settings → Privacy & Security.

Notes:
- Free Apple ID signing expires after **7 days**. Re-run `xtool dev` weekly to re-sign.
- xtool's Apple ID login has broken between releases before, so expect an occasional re-sign failure.
- Watch [xtool #352](https://github.com/xtool-org/xtool/issues/352): an entitlement can be silently left off the App ID.

Lessons from the first build are recorded in `ios/README.md`.

### Hub daemon (Linux)

Python 3.12 and [uv](https://docs.astral.sh/uv/); avahi-daemon running (`avahi-utils` for `avahi-browse`). Run, install and firewall steps are in `hub/README.md`.
