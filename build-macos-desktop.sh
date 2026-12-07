#!/usr/bin/env bash
# Atlas — Build Native Rust (Tauri v2) Desktop App (.app / .dmg) on macOS
#
# Usage:
#   bash build-macos-desktop.sh            # fast local Atlas.app build & launch
#   bash build-macos-desktop.sh --dmg      # standalone Atlas.dmg with embedded Python 3.12
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

if ! command -v cargo >/dev/null 2>&1; then
  echo "[macos] Installing Rust toolchain..."
  curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
  source "$HOME/.cargo/env"
fi

if [[ "${1:-}" == "--dmg" ]]; then
  python3 -m pip install -q pillow
  python3 desktop/scripts/stage_runtime.py
  if ! command -v cargo-tauri >/dev/null 2>&1; then
    cargo install tauri-cli --version "^2.0.0" --locked
  fi
  cd "$ROOT/desktop/src-tauri"
  cargo tauri build --config tauri.bundle.json
  echo "[macos] Standalone .dmg ready under desktop/src-tauri/target/release/bundle/dmg/"
else
  bash install.sh
  cd "$ROOT/desktop/src-tauri"
  cargo build --release
  echo "[macos] Launching native Atlas client..."
  "$ROOT/desktop/src-tauri/target/release/atlas-desktop" &
fi
