#!/usr/bin/env bash
# Try the connection now that the A2DP endpoint exists. Every external call is bounded.
set -uo pipefail
MAC="${1:-38:FB:A0:86:43:0C}"
UID_C=$(id -u codex); RT="/run/user/$UID_C"
as_codex() { sudo -n -u codex env XDG_RUNTIME_DIR="$RT" "$@"; }

echo "=== 0. clean state ==="
pkill -f bluetoothctl 2>/dev/null && echo "killed stale bluetoothctl" || echo "no stale client"
sudo -n timeout 6 bluetoothctl power on >/dev/null 2>&1
sudo -n timeout 6 bluetoothctl pairable on >/dev/null 2>&1

echo "=== 1. scan (25s) ==="
sudo -n timeout 32 bluetoothctl --timeout 24 scan on 2>&1 | grep -iE 'NEW.*(Baseus|BC1)|baseus' | tail -5 || echo "  Baseus not seen in scan"
FOUND=$(sudo -n timeout 8 bluetoothctl devices 2>/dev/null | grep -i 'baseus' | awk '{print $2}' | head -1)
echo "  discovered MAC: ${FOUND:-none}"
[ -n "${FOUND:-}" ] && MAC="$FOUND"

echo "=== 2. pair (bounded 40s) ==="
sudo -n timeout 45 bluetoothctl --agent NoInputNoOutput --timeout 38 pair "$MAC" 2>&1 \
  | grep -vE 'CHG.*UUIDs' | tail -8
sleep 1
echo "--- state right after pair ---"
sudo -n timeout 8 bluetoothctl info "$MAC" 2>/dev/null | grep -E 'Name:|Paired:|Bonded:|Trusted:|Connected:' || echo "  no device entry"

echo "=== 3. connect (bounded 30s) ==="
sudo -n timeout 35 bluetoothctl --timeout 28 connect "$MAC" 2>&1 | tail -6
sleep 3
echo "--- state after connect ---"
sudo -n timeout 8 bluetoothctl info "$MAC" 2>/dev/null | sed -n '1,26p' || echo "  no device entry"

echo "=== 4. audio graph: did PipeWire pick it up? ==="
as_codex timeout 8 wpctl status 2>/dev/null | sed -n '/^Audio/,/^Video/p' | head -22
echo "--- cards ---"
as_codex timeout 8 pactl list cards short 2>/dev/null | head -5
echo "--- profiles ---"
as_codex timeout 8 pactl list cards 2>/dev/null | grep -E 'Active Profile|a2dp-sink|a2dp-source|headset-head-unit|off$' | head -10

echo "=== 5. bluez journal tail ==="
sudo -n timeout 8 journalctl -u bluetooth --no-pager -n 8 2>/dev/null | tail -8