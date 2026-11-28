#!/usr/bin/env bash
# Installs the Spielberg keypad udev rule (asks for sudo). Run it yourself; then replug the pad.
set -euo pipefail

src="$(cd "$(dirname "$0")/.." && pwd)/udev/70-spielberg-keypad.rules"
dst=/etc/udev/rules.d/70-spielberg-keypad.rules

echo "Installing $dst:"
echo "----"
cat "$src"
echo "----"
sudo install -m 0644 "$src" "$dst"
sudo udevadm control --reload
sudo udevadm trigger --subsystem-match=input --subsystem-match=hidraw --subsystem-match=usb
echo "Done. Unplug and replug the keypad, then check:"
echo "  getfacl /dev/input/by-id/usb-1189_8890-event-kbd   # should list user:$USER:rw-"
