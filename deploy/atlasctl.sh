#!/usr/bin/env bash
# atlasctl -- one command for the whole atlas stack on this machine.
#
#   ./deploy/atlasctl.sh status          health of every unit (one line each)
#   ./deploy/atlasctl.sh up|down         start / stop the stack (idempotent scripts)
#   ./deploy/atlasctl.sh restart [unit]  restart the stack, or one named unit
#   ./deploy/atlasctl.sh logs <unit>     tail one unit's log
#   ./deploy/atlasctl.sh doctor          capability matrix of every owner face
#   ./deploy/atlasctl.sh token           print the gateway token source (never the token)
#
# Systemd is the preferred path (survives reboots, see deploy/systemd/); these
# subcommands call the exact same scripts so both paths behave identically.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT="$PWD"
RUN_DIR="$ROOT/run"
PY="$ROOT/.venv/bin/python"

# port:unit:marker  (the marker is what /proc/<pid>/cmdline must contain)
UNITS=(
  "8100:legacy:app:app"
  "8101:gateway:services.gateway.service"
  "8102:run:deploy.compose.run_app"
  "8103:tools-artifacts:serve_tools_artifacts"
  "8104:memory:deploy.compose.memory_app"
  "8105:artifacts:serve_tools_artifacts"
  "8106:employees:deploy.compose.employees_app"
  "8107:scheduler:deploy.compose.scheduler_app"
  "8108:mcp:deploy.compose.mcp_app"
  "8109:workbench:serve_workbench"
  "8110:desktop:deploy.compose.desktop_app"
  "8111:model:services.model.service"
  "8114:browser:deploy.compose.browser_app"
  "8113:skills:deploy.compose.skills_app"
  "8120:voice:deploy.compose.voice_app"
)

code() { curl -s -m 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$1$2" 2>/dev/null || echo 000; }

cmd_status() {
  local slim_mode="${ATLAS_SLIM_MODE:-1}"
  if sudo -n test -r /etc/atlas.env 2>/dev/null; then
    local env_slim
    env_slim=$(sudo -n grep -E '^ATLAS_SLIM_MODE=' /etc/atlas.env 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '\r')
    [ -n "$env_slim" ] && slim_mode="$env_slim"
  fi
  if [ "$slim_mode" != "0" ]; then
    echo "=== JARVIS SLIM CORE MODE (ATLAS_SLIM_MODE=$slim_mode) ==="
    printf '%-18s %-6s %-6s %-10s %s\n' UNIT PORT HEALTH PID LOG
    local wb_health wb_pid="-"
    wb_health=$(code 8109 /health/ready)
    if [ -f "$RUN_DIR/svc-workbench.pid" ]; then
      local cand
      cand=$(cat "$RUN_DIR/svc-workbench.pid" 2>/dev/null)
      if [ -n "${cand:-}" ] && tr '\0' ' ' < "/proc/$cand/cmdline" 2>/dev/null | grep -q "serve_workbench"; then
        wb_pid="$cand"
      else
        wb_pid="stale"
      fi
    fi
    printf '%-18s %-6s %-6s %-10s %s\n' "workbench(slim)" "8109" "$wb_health" "$wb_pid" "$RUN_DIR/svc-workbench.log"
    local bt_st
    bt_st=$(systemctl is-active atlas-bt-wake.service 2>/dev/null || echo "inactive")
    printf '%-18s %-6s %-6s %-10s %s\n' "bt-wake(systemd)" "ws" "$bt_st" "systemd" "$RUN_DIR/svc-bt-wake.log"
    return 0
  fi
  printf '%-16s %-6s %-6s %-8s %s\n' UNIT PORT HEALTH PID LOG
  for entry in "${UNITS[@]}"; do
    IFS=':' read -r port name marker <<< "$entry"
    # Probe order matters: M1 legacy only has /status, owners expose /health/live,
    # and a few answer /health/ready. First non-404 wins; 000 means nothing listens.
    # The gateway is judged by /health/ready only: its /health/live keeps answering
    # 200 even when its config is invalid and every API route returns 500 (seen on
    # VM202 after a reboot), which would make this table lie.
    health=000
    if [ "$name" = "gateway" ]; then
      health=$(code "$port" /health/ready)
    else
      for candidate in /health/live /health/ready /status; do
        got=$(code "$port" "$candidate")
        if [ "$got" != "404" ] && [ "$got" != "000" ]; then health="$got"; break; fi
        health="$got"
      done
    fi
    pid="-"
    if [ -f "$RUN_DIR/svc-$name.pid" ]; then
      candidate=$(cat "$RUN_DIR/svc-$name.pid" 2>/dev/null)
      if [ -n "${candidate:-}" ] && tr '\0' ' ' < "/proc/$candidate/cmdline" 2>/dev/null | grep -q "$marker"; then
        pid="$candidate"
      else
        pid="stale"
      fi
    fi
    log="$RUN_DIR/svc-$name.log"
    [ -f "$log" ] || log="-"
    case "$name" in
      legacy) pid="external" ;;
      artifacts) pid="shared:tools-artifacts" ;;
      model) pid="external" ;;
    esac
    printf '%-16s %-6s %-6s %-8s %s\n' "$name" "$port" "$health" "$pid" "$log"
  done
}

cmd_doctor() {
  echo "--- gateway /api/v1/status ---"
  curl -s -m 5 http://127.0.0.1:8101/api/v1/status | head -c 900; echo
  # desktop/browser expose /capabilities; voice only has /status (no capability face).
  for face in desktop browser; do
    echo "--- /api/v1/$face/capabilities ---"
    curl -s -m 8 "http://127.0.0.1:8101/api/v1/$face/capabilities" | head -c 400; echo
  done
  echo "--- /api/v1/voice/status ---"
  curl -s -m 8 http://127.0.0.1:8101/api/v1/voice/status | head -c 300; echo
}

cmd_logs() {
  local name="${1:-}"
  if [ -z "$name" ]; then
    echo "usage: $0 logs <unit>   (units: $(printf '%s ' "${UNITS[@]%%:*}" | tr ':' ' '))"
    exit 2
  fi
  local log="$RUN_DIR/svc-$name.log"
  [ -f "$log" ] || { echo "no log for $name ($log)"; exit 1; }
  tail -n 40 "$log"
}

cmd_token() {
  # Never print the token: point at where the running gateway keeps it.
  local pid
  pid=$(tr '\0' ' ' < "/proc/$(pgrep -f services.gateway.service | head -1)/cmdline" 2>/dev/null | wc -c)
  if [ "${pid:-0}" -eq 0 ]; then
    echo "gateway not running"
    exit 1
  fi
  echo "token source: /proc/<gateway-pid>/environ (ATLAS_GATEWAY_TOKEN), 0600-equivalent"
  echo "read it with: sudo -n tr '\\0' '\\n' < /proc/<gateway-pid>/environ | grep ATLAS_GATEWAY_TOKEN"
  echo "workbench login: http://127.0.0.1:8109/ (Basic auth, password = that token)"
}

case "${1:-status}" in
  status) cmd_status ;;
  up) bash deploy/vm202-services-up.sh ;;
  down) bash deploy/vm202-services-down.sh ;;
  restart)
    shift
    if [ "$#" -gt 0 ]; then
      bash deploy/vm202-restart-unit.sh "$@"
    else
      bash deploy/vm202-services-down.sh && bash deploy/vm202-services-up.sh
    fi
    ;;
  logs) shift; cmd_logs "${1:-}" ;;
  doctor) cmd_doctor ;;
  token) cmd_token ;;
  *) echo "usage: $0 {status|up|down|restart [unit...]|logs <unit>|doctor|token}"; exit 2 ;;
esac