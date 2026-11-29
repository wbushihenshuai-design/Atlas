#!/usr/bin/env bash
# Start only the run microservice (Wave 2: contract HTTP owner, loopback :8102).
# Upstream keys live in the model service; nothing secret is printed/persisted.
set -euo pipefail
cd "$(dirname "$0")/../.."
PORT="${PORT:-8102}"
HOST="${HOST:-127.0.0.1}"
exec ./.venv/bin/python -m uvicorn services.run.service:create_app --factory --host "$HOST" --port "$PORT"
