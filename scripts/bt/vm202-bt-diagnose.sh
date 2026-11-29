#!/usr/bin/env bash
# Understand WHY bonding does not persist: clear stale client, one bounded pair
# attempt, then read bluetoothd's own journal for the reason.
set -uo pipefail
MAC="${1:-38:FB:A0:86:43:0C}"
AD=$(ls /var/lib/bluetooth 2>/dev/null | head -1)

echo "=== 0. clear stale clients + old state ==="
pkill -f 'bluetoothctl' 2>/dev/null && echo "killed stale bluetoothctl" || echo "no stale client"
sudo -n bluetoothctl remove "$MAC" >/dev/null 2>&1 && echo "removed old device entry" || echo "nothing to remove"
sleep 1
echo "--- link-key storage dir ---"
ls -la /var/lib/bluetooth/"${AD:-none}" 2>/dev/null | head -6
ls -la /var/lib/bluetooth/"${AD:-none}"/"$MAC" 2>/dev/null | head -4 || echo "  (no per-device dir yet)"

echo "=== 1. journal before ==="
sudo -n journalctl -u bluetooth --no-pager -n 5 2>/dev/null | tail -5

echo "=== 2. one bounded pair attempt (30s) ==="
sudo -n timeout 40 bluetoothctl --agent NoInputNoOutput --timeout 30 pair "$MAC" 2>&1 \
  | grep -vE 'CHG.*UUIDs|NEW.*UUIDs' | tail -10

echo "=== 3. journal AFTER the attempt (the real reason lives here) ==="
sudo -n journalctl -u bluetooth --no-pager -n 25 2>/dev/null | tail -25

echo "=== 4. did bluez store a link key? ==="
ls -la /var/lib/bluetooth/"${AD:-none}"/"$MAC" 2>/dev/null | head -5 || echo "  no device dir -> bond not stored"
sudo -n bluetoothctl info "$MAC" 2>/dev/null | grep -E 'Paired:|Bonded:|Connected:|LegacyPairing:'

echo "=== 5. controller-level counters (pairing attempts) ==="
sudo -n timeout 8 hciconfig hci0 2>/dev/null | head -4 || echo "  hciconfig missing"
sudo -n timeout 8 btmon --help >/dev/null 2>&1 && echo "btmon available for a live capture if needed"