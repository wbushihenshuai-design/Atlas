#!/usr/bin/env bash
# Install the BT/audio stack, make it boot-persistent (linger + user units), then scan.
set -uo pipefail
echo "=== 1. packages ==="
sudo -n DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
  bluez pipewire pipewire-pulse wireplumber libspa-0.2-bluetooth alsa-utils pulseaudio-utils 2>&1 | tail -4

echo "=== 2. bluetooth service ==="
sudo -n systemctl enable --now bluetooth 2>&1 | tail -2
systemctl is-enabled bluetooth; systemctl is-active bluetooth

echo "=== 3. user services persist across reboot (linger) ==="
sudo -n loginctl enable-linger codex && echo "linger enabled"
UID_C=$(id -u codex)
export XDG_RUNTIME_DIR="/run/user/$UID_C"
ls -d "$XDG_RUNTIME_DIR" 2>/dev/null || echo "  (runtime dir not yet created; user manager starts on demand)"

echo "=== 4. start pipewire stack for codex ==="
sudo -n -u codex env XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" systemctl --user enable --now \
  pipewire.socket pipewire-pulse.socket wireplumber 2>&1 | tail -4
sudo -n -u codex env XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" systemctl --user is-active \
  pipewire pipewire-pulse wireplumber 2>/dev/null | tr '\n' ' '; echo

echo "=== 5. adapter state ==="
sudo -n bluetoothctl show 2>&1 | head -12

echo "=== 6. scan for 25s (put the headset in pairing mode now) ==="
sudo -n timeout 28 bluetoothctl --timeout 25 scan on 2>&1 | grep -iE 'NEW|Device|Discovery' | head -25 || true
echo "=== devices seen ==="
sudo -n bluetoothctl devices 2>&1 | head -12