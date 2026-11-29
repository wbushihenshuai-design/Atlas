#!/usr/bin/env bash
# Start only the gateway microservice (Wave 1: legacy proxy + /api/v1).
# The bearer token stays in the environment; it is never printed or persisted.
set -euo pipefail
cd "$(dirname "$0")/../.."
PORT="${PORT:-8101}"
HOST="${HOST:-127.0.0.1}"
exec ./.venv/bin/python -m uvicorn services.gateway.service:create_app --factory --host "$HOST" --port "$PORT"