#!/usr/bin/env bash
# Verify the BT takeover actually landed: standard kernel, USB bus, hci adapter.
set -uo pipefail
echo "=== kernel / boot ==="
uname -r
cat /proc/cmdline | cut -c1-110

echo "=== usb bus ==="
ls /sys/bus/usb/devices 2>/dev/null | head -12 || echo "no usb devices"
echo "--- controller driver ---"
for d in /sys/bus/pci/devices/*; do
  [ "$(cat "$d/class" 2>/dev/null)" = "0x0c0330" ] && echo "  xhci at $(basename "$d") -> $(readlink -f "$d/driver" 2>/dev/null || echo NO_DRIVER)"
  [ "$(cat "$d/class" 2>/dev/null)" = "0x0c0300" ] && echo "  uhci at $(basename "$d") -> $(readlink -f "$d/driver" 2>/dev/null || echo NO_DRIVER)"
done

echo "=== usb device identities ==="
for dev in /sys/bus/usb/devices/*; do
  [ -f "$dev/idVendor" ] || continue
  v=$(cat "$dev/idVendor"); p=$(cat "$dev/idProduct" 2>/dev/null)
  [ "$v:$p" = "1d6b:0001" ] || [ "$v:$p" = "1d6b:0002" ] || [ "$v:$p" = "1d6b:0003" ] && continue
  printf '  %-10s %s:%s  speed=%s  product=%s\n' "$(basename "$dev")" "$v" "$p" \
    "$(cat "$dev/speed" 2>/dev/null)" "$(cat "$dev/product" 2>/dev/null)"
done

echo "=== bluetooth ==="
ls /sys/class/bluetooth 2>/dev/null || echo "  NO hci device"
command -v hciconfig >/dev/null 2>&1 && hciconfig -a 2>/dev/null | head -8 || echo "  hciconfig not installed (bluez missing)"
sudo -n dmesg 2>/dev/null | grep -iE 'bluetooth|btusb|btmtk|mt79' | tail -8

echo "=== firmware loaded? ==="
sudo -n dmesg 2>/dev/null | grep -iE 'firmware.*mt79|BT_RAM_CODE' | tail -3 || true

echo "=== services after this reboot ==="
cd /opt/atlas || exit 0
bash deploy/atlasctl.sh status | grep -c ' 200 ' | xargs -I{} echo "  healthy units: {} / 15"
systemctl is-active atlas-legacy atlas-model atlas-stack atlas-stack-watch.timer dsh nginx docker | tr '\n' ' '; echo
systemctl --failed --no-pager --plain 2>/dev/null | head -4