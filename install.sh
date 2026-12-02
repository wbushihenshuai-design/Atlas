#!/usr/bin/env bash
# Jarvis Slim Core — One-Command Open-Source Installer & Self-Healing Bootstrap
#
# Usage:
#   bash install.sh                  # Provision .venv + Rust agent-browser + headless Chromium + ~/.config/jarvis/jarvis.env
#   bash install.sh --https          # Also enable one-command self-signed HTTPS (ATLAS_TLS_SELF_SIGNED=1) for LAN mic recording
#   bash install.sh --user-service   # Also register & start rootless `systemctl --user` service (`jarvis-slim.service` on :8109)
#   bash install.sh --doctor         # Inspect host / browser / hijack-free desktop / extension readiness
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

# Clean user curlrc/proxy interference during local bootstrap
unset HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy

if ! command -v python3 >/dev/null 2>&1; then
  echo "[install] python3 not found; attempting package install if passwordless sudo is available..."
  if command -v apt-get >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    sudo -n apt-get update && sudo -n apt-get install -y python3 python3-venv python3-pip
  else
    echo "ERROR: Python >= 3.11 is required. Please install python3 and python3-venv first." >&2
    exit 1
  fi
fi

if [ "${1:-}" = "--doctor" ] || [ "${1:-}" = "doctor" ]; then
  exec python3 "$ROOT/scripts/jarvis_bootstrap.py" doctor
fi

exec python3 "$ROOT/scripts/jarvis_bootstrap.py" init "$@"
