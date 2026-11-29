#!/usr/bin/env bash
# Launch the GTK fixture on Xvfb :98 and run the real desktop acceptance probe.
set -uo pipefail
cd /opt/atlas || exit 1

pkill -f atlas-gtk-fixture >/dev/null 2>&1 || true
sleep 0.3

setsid env DISPLAY=:98 python3 /tmp/atlas-gtk-fixture.py >/tmp/fixture.log 2>&1 < /dev/null &
sleep 2.5

echo "--- fixture log ---"
tail -3 /tmp/fixture.log 2>/dev/null || true
echo "--- x windows ---"
DISPLAY=:98 xdotool search --name "ATLAS Desktop Fixture" 2>/dev/null | head -3 || true
echo "--- acceptance probe ---"
PYTHONPATH=/opt/atlas DISPLAY=:98 .venv/bin/python /tmp/desktop-accept.py
rc=$?
echo "--- probe exit: $rc ---"
exit "$rc"