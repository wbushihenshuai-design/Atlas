#!/usr/bin/env bash
# Full gateway face sweep with the real gateway token (token never printed).
set -uo pipefail
cd /opt/atlas || exit 1
export NO_PROXY=127.0.0.1,localhost no_proxy=127.0.0.1,localhost
unset http_proxy HTTP_PROXY https_proxy HTTPS_PROXY 2>/dev/null || true
TOKEN=$(sudo -n grep -m1 '^ATLAS_GATEWAY_TOKEN=' /etc/atlas.env | cut -d= -f2-)
[ -n "${TOKEN:-}" ] || { echo "FATAL: no token in /etc/atlas.env"; exit 1; }
.venv/bin/python /tmp/face-sweep.py "$TOKEN"