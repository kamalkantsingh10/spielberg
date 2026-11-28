# Digest: USB macro keypad on Wayland (round 1, agent 1)

Accessed for all sources: 2026-11-27.

## Findings

1. **Claim:** Cheap CH57x/CH55x macropads are plain USB/Bluetooth HID devices. Out of the box their keys may just send ordinary characters, so they need reprogramming. One author first mapped the keys to F13–F25, but the desktop (KDE) already bound those codes, so he switched to Ctrl+Alt+Shift+letter. He programmed the pad on Linux with ch57x-keyboard-tool (YAML config, then `validate` and `upload`). The pad has a single real layer. A udev rule on the VID/PID (example 1189:8840) with MODE="666" removes the need for sudo. A reader comment describes using python-evdev to grab the device, which requires the `input` group.
   - Source: https://hackaday.com/2025/07/30/linux-fu-the-cheap-macropad-conundrum
   - Publisher: Hackaday (Al Williams) | pub_date: 2025-07-30 | confidence: medium-high | class: capability

2. **Claim:** ch57x-keyboard-tool supports VID:PID 1189:8890, 1189:8840 and 1189:8842 (vendor 0x1189). Reported layouts include 3x1 + 1 knob ("limited": modifiers only on the first key of a sequence), 3x2, 3x3, 4x1 and 3x4. It writes the bindings into the keyboard and exits; it does not listen for keys. The README's udev rule for programming is `SUBSYSTEM=="usb", ATTR{idVendor}=="1189", ATTR{idProduct}=="8890", TAG+="uaccess"`. Programming requires a USB cable even for wireless models. Overriding VID/PID does not make arbitrary pads programmable.
   - Source: https://github.com/kriomant/ch57x-keyboard-tool
   - Publisher: GitHub (project README) | pub_date: living README; crate 1.7.0 listed on docs.rs | confidence: high | class: capability / limit

3. **Claim:** The AUR packages ch57x-keyboard-tool, which covers "ch57x and ch55x (e.g. ch552/ch552g)" macro keyboards. A user guide warns that the pad's EEPROM has limited write cycles, so programming should be done once and not repeatedly. This is from a search summary.
   - Source: https://aur.archlinux.org/packages/ch57x-keyboard-tool ; https://www.teklynk.dev/blog/macro-keypad-for-shortcuts-and-automations
   - Publisher: Arch AUR; personal blog | pub_date: unknown | confidence: medium | class: capability / limit

4. **Claim:** python-evdev provides `dev.grab()` ("become the sole recipient of all incoming input events"), `ungrab()` and a context manager, plus `read_loop()` and `async_read_loop()` for reading events and `evdev.list_devices()` for discovering devices. The tutorial does not document the permissions needed.
   - Source: https://python-evdev.readthedocs.io/en/latest/tutorial.html
   - Publisher: python-evdev docs | pub_date: "latest" (undated) | confidence: high | class: capability

5. **Claim:** The GlobalShortcuts portal arrived in GNOME 48 ("apps can register system-wide shortcuts that work even when the app lacks focus"). Debian moved xdg-desktop-portal-gnome 48 to unstable in March 2025, and 49/50 brought further GlobalShortcuts fixes. **Ubuntu 24.04 ships GNOME 46, so this portal is not available there.** Even on GNOME 48, users report setup-popup problems. The GNOME 48 page and Debian changelog were seen only as search summaries; the 46 non-availability is inferred from 48 being the version that introduced it.
   - Source: https://release.gnome.org/48/developers/ ; https://tracker.debian.org/media/packages/x/xdg-desktop-portal-gnome/changelog-49.0-1 ; https://discourse.gnome.org/t/issue-with-global-shortcuts-setup-popup-in-gnome-48/27946
   - Publisher: GNOME release notes; Debian tracker; GNOME Discourse | pub_date: 2025-03 onward | confidence: medium-high | class: version-compat

## Leads worth chasing
- Exact evdev exposure of 1189:8890 pads: how many /dev/input/event* nodes (keyboard + consumer + mouse interfaces), and whether `/dev/input/by-id/usb-...-event-kbd` is stable and unique. Check reports of these pads sharing the generic VID/PID 1189:8890 so that two units can't be told apart. If so, use by-path or the USB port.
- udev rule for runtime evdev access without the input group: `SUBSYSTEM=="input", ATTRS{idVendor}=="1189", ... TAG+="uaccess"` (works only for the active seat user, which suits a user service) or MODE/GROUP. This needs a primary source (systemd/udev docs).
- Confirm with libevdev/kernel docs that EVIOCGRAB stops GNOME/Mutter (libinput) from receiving the events, and how a grab behaves across hotplug (the grab must be reacquired after re-enumeration; pyudev monitor or retry loop).
- The supported key list (`show-keys` / doc/actions.md), to confirm F13–F24 are available. With an evdev grab, the key codes the pad sends don't matter, because they never reach GNOME.

## Looked for but could not find
- A primary source listing the exact key codes cheap pads send by default (sources only say "normal characters").
- Release date of the latest ch57x-keyboard-tool version (README release section empty in fetch).
- Kernel/libevdev documentation of EVIOCGRAB semantics (not fetched due to budget).
- Hotplug guidance specific to python-evdev.
