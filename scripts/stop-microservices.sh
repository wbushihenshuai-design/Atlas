#!/usr/bin/env bash
# Stop only processes started by start-microservices.sh (PID + /proc identity check).
set -u
RUN_DIR="${ATLAS_RUN_DIR:-$HOME/.local/state/atlas}"
for name in gateway model; do
  file="$RUN_DIR/$name.pid"
  [ -f "$file" ] || continue
  pid="$(cat "$file")"
  if [ -r "/proc/$pid/cmdline" ] && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'uvicorn'; then
    kill "$pid" 2>/dev/null || true
  fi
  rm -f "$file"
done
