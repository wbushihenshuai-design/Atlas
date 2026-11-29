#!/usr/bin/env bash
# Serve the two fixture pages, then run the browser acceptance probe.
set -uo pipefail
cd /opt/atlas || exit 1

mkdir -p /tmp/atlas-web
cat > /tmp/atlas-web/index.html <<'HTML'
<!doctype html><html><head><title>ATLAS-BROWSER-OK</title></head>
<body><h1>ATLAS browser fixture</h1><input id="q" autofocus></body></html>
HTML
cat > /tmp/atlas-web/second.html <<'HTML'
<!doctype html><html><head><title>SECOND</title></head>
<body><h1>second page</h1><textarea autofocus></textarea></body></html>
HTML

pkill -f "http.server 8899" >/dev/null 2>&1 || true
sleep 0.3
setsid python3 -m http.server 8899 --bind 127.0.0.1 --directory /tmp/atlas-web \
  >/tmp/atlas-web.log 2>&1 < /dev/null &
sleep 1.2
curl -s -o /dev/null -w 'fixture http: %{http_code}\n' http://127.0.0.1:8899/ || true

PYTHONPATH=/opt/atlas DISPLAY=:98 .venv/bin/python /tmp/browser-accept.py
rc=$?
echo "--- probe exit: $rc ---"
pkill -f "http.server 8899" >/dev/null 2>&1 || true
exit "$rc"