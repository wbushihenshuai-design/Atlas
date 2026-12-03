#!/usr/bin/env bash
# Atlas container entrypoint — zero-config startup:
#   * auto-generates & persists a random 32-byte ATLAS_GATEWAY_TOKEN (0600) when unset;
#   * auto-downloads SenseVoiceSmall int8 ASR on first start (ATLAS_SKIP_MODEL_DOWNLOAD=1 to skip);
#   * defaults to single-process Slim Core + zero-key voice, then execs the workbench server.
set -euo pipefail
cd /app

mkdir -p /app/data /app/models

# 1. Gateway token: explicit env wins; otherwise reuse / persist a random secret.
if [ -z "${ATLAS_GATEWAY_TOKEN:-}" ]; then
  if [ ! -s /app/data/.gateway_token ]; then
    python -c "import secrets; print(secrets.token_hex(32))" > /app/data/.gateway_token
  fi
  chmod 600 /app/data/.gateway_token
  ATLAS_GATEWAY_TOKEN="$(cat /app/data/.gateway_token)"
  export ATLAS_GATEWAY_TOKEN
fi

# 2. Zero-key out-of-the-box defaults (each overridable via compose environment).
export ATLAS_SLIM_MODE="${ATLAS_SLIM_MODE:-1}"
export ATLAS_WORKBENCH_BIND_HOST="${ATLAS_WORKBENCH_BIND_HOST:-0.0.0.0}"
export ATLAS_WORKBENCH_PORT="${ATLAS_WORKBENCH_PORT:-8109}"
export ATLAS_ASR_ENGINE="${ATLAS_ASR_ENGINE:-sensevoice}"
export ATLAS_TTS_ENGINE="${ATLAS_TTS_ENGINE:-edge}"

# 3. SenseVoiceSmall int8 offline ASR model (~230 MB) on first container start.
if [ "${ATLAS_SKIP_MODEL_DOWNLOAD:-0}" != "1" ] && [ ! -f /app/models/sense-voice-small/model.int8.onnx ]; then
  echo "[entrypoint] Downloading SenseVoiceSmall int8 ASR model ..."
  python scripts/download_sensevoice.py --dest /app/models/sense-voice-small \
    || echo "[entrypoint] WARN: model download failed; text chat still works. Retry: docker compose restart atlas"
fi

exec python deploy/compose/serve_workbench.py