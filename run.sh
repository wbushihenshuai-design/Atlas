#!/usr/bin/env bash
# atlas / run.sh -- 本地启动（无需 Wine、无需 Windows、无需桌面）
set -euo pipefail
cd "$(dirname "$0")"

PY="${PY:-.venv/bin/python}"
PORT="${PORT:-8100}"

if [ ! -x "$PY" ]; then
  python3 -m venv .venv
  ./.venv/bin/pip -q install --upgrade pip
  ./.venv/bin/pip -q install fastapi "uvicorn[standard]" httpx pypdf python-docx openpyxl
  echo "venv ready"
fi

# 没有 config.json 时进入 mock 模式，便于零 Key 验证链路
if [ ! -f config.json ] && [ -z "${LLM_API_KEY:-}" ]; then
  export LLM_MOCK=1
  echo "no config.json / no LLM_API_KEY -> LLM_MOCK=1 (人工造一条假回复，用于验证工具循环)"
fi

echo "listening on http://127.0.0.1:${PORT}"
exec "$PY" -m uvicorn app:app --host 127.0.0.1 --port "$PORT" --log-level info