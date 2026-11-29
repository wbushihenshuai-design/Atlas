#!/usr/bin/env bash
# Where does the BT link stand, and what did the last voice round do?
set -uo pipefail
MAC="38:FB:A0:86:43:0C"
UID_C=$(id -u codex); RT="/run/user/$UID_C"
as_codex() { sudo -n -u codex env XDG_RUNTIME_DIR="$RT" "$@"; }

echo "=== 1. bluez link state ==="
sudo -n timeout 8 bluetoothctl info "$MAC" 2>/dev/null | grep -E 'Name:|Paired:|Bonded:|Trusted:|Connected:|ServicesResolved:'
echo "--- controller ---"
sudo -n timeout 8 bluetoothctl show 2>/dev/null | grep -E 'Powered|Pairable|Discovering'
echo "--- hci counters (link up?) ---"
sudo -n timeout 8 hciconfig hci0 2>/dev/null | sed -n '1,5p'

echo "=== 2. pulseaudio side ==="
as_codex timeout 8 pactl info 2>/dev/null | grep -E 'Server Name|Default Sink|Default Source'
echo "--- card profile ---"
as_codex timeout 8 pactl list cards 2>/dev/null | grep -E 'Name: bluez_card|Active Profile' | head -4
echo "--- sinks ---"
as_codex timeout 8 pactl list short sinks 2>/dev/null | head -4
echo "--- sources ---"
as_codex timeout 8 pactl list short sources 2>/dev/null | head -4
echo "--- any active capture (source-output)? ---"
as_codex timeout 8 pactl list short source-outputs 2>/dev/null | head -3
echo "--- any active playback (sink-input)? ---"
as_codex timeout 8 pactl list short sink-inputs 2>/dev/null | head -3

echo "=== 3. last voice round ==="
if [ -f /tmp/bt-round.log ]; then tail -25 /tmp/bt-round.log; else echo "  no round log"; fi
echo "--- artifacts ---"
ls -l /tmp/bt-turn.pcm /tmp/bt-turn.wav /tmp/bt-reply.mp3 2>/dev/null
echo "--- process still alive? ---"
pgrep -af 'bt-voice-round|parecord' | head -3 || echo "  round finished"

echo "=== 4. bluez journal (last 3 min) ==="
sudo -n timeout 8 journalctl -u bluetooth --since '-3 min' --no-pager 2>/dev/null | tail -8