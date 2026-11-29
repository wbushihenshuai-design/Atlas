#!/usr/bin/env bash
# Start only the model microservice. Provider secrets stay in this process.
set -euo pipefail
cd "$(dirname "$0")/../.."
PORT="${PORT:-8111}"
HOST="${HOST:-127.0.0.1}"
exec ./.venv/bin/python -m uvicorn services.model.service:create_app --factory --host "$HOST" --port "$PORT"
