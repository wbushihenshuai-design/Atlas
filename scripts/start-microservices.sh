#!/usr/bin/env bash
# Start model + gateway as separate processes on loopback.
set -euo pipefail
cd "$(dirname "$0")/.."
RUN_DIR="${ATLAS_RUN_DIR:-$HOME/.local/state/atlas}"
mkdir -p "$RUN_DIR"

# Export provider configuration without printing it to the terminal.
eval "$(./.venv/bin/python - <<'PY'
import json, os, shlex
from pathlib import Path
p = Path('config.json')
c = json.loads(p.read_text()) if p.exists() else {}
for key, env in [('base_url','LLM_BASE_URL'),('model','LLM_MODEL'),('api_key','LLM_API_KEY'),('reasoning_effort','LLM_REASONING_EFFORT')]:
    value = os.environ.get(env, c.get(key, ''))
    if value:
        print(f'export {env}={shlex.quote(str(value))}')
PY
)"

./services/model/run.sh > "$RUN_DIR/model.log" 2>&1 &
MODEL_PID=$!
echo "$MODEL_PID" > "$RUN_DIR/model.pid"
for i in $(seq 1 30); do
  sleep 1
  if curl -sf -m 2 http://127.0.0.1:8111/health/ready >/dev/null 2>&1; then break; fi
  if ! kill -0 "$MODEL_PID" 2>/dev/null; then cat "$RUN_DIR/model.log"; exit 1; fi
done

ATLAS_MODEL_SERVICE_URL="http://127.0.0.1:8111/api/v1" \
  nohup ./.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 8100 --log-level warning \
  > "$RUN_DIR/gateway.log" 2>&1 &
GATEWAY_PID=$!
echo "$GATEWAY_PID" > "$RUN_DIR/gateway.pid"

for i in $(seq 1 30); do
  sleep 1
  if curl -sf -m 2 http://127.0.0.1:8100/status >/dev/null 2>&1; then
    echo "READY model=http://127.0.0.1:8111 gateway=http://127.0.0.1:8100"
    exit 0
  fi
  if ! kill -0 "$GATEWAY_PID" 2>/dev/null; then cat "$RUN_DIR/gateway.log"; exit 1; fi
done
cat "$RUN_DIR/gateway.log"
exit 1
