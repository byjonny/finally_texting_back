#!/bin/bash
set -e

ROOT="$(cd "$(dirname "$0")" && pwd)"
LOGS="$ROOT/.logs"
mkdir -p "$LOGS"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/bin:$PATH"

# ── colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; RESET='\033[0m'

log() { echo -e "${BOLD}[start]${RESET} $*"; }

port_in_use() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1
}

print_port_owner() {
  lsof -nP -iTCP:"$1" -sTCP:LISTEN 2>/dev/null || true
}

kill_port_processes() {
  local port="$1"
  local name="$2"
  local pids
  pids="$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true)"
  if [ -z "$pids" ]; then
    return
  fi

  log "${YELLOW}Stopping existing ${name} process on :${port}...${RESET}"
  print_port_owner "$port"
  kill $pids 2>/dev/null || true

  for _ in $(seq 1 20); do
    if ! port_in_use "$port"; then
      return
    fi
    sleep 0.25
  done

  log "${YELLOW}Force-stopping ${name} process on :${port}...${RESET}"
  kill -9 $pids 2>/dev/null || true
}

require_port_free() {
  local port="$1"
  local name="$2"
  if port_in_use "$port"; then
    echo -e "${RED}${name} cannot start: port ${port} is already in use.${RESET}"
    print_port_owner "$port"
    echo ""
    echo -e "Stop the existing process first, or press ${BOLD}Ctrl+C${RESET} in the terminal where ./start.sh is already running."
    exit 1
  fi
}

# ── cleanup on exit ───────────────────────────────────────────────────────────
PIDS=()
cleanup() {
  if [ ${#PIDS[@]} -eq 0 ]; then
    return
  fi
  echo ""
  log "Shutting down..."
  for pid in "${PIDS[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null
  log "Done."
}
trap cleanup EXIT INT TERM

# ── clear stale processes ─────────────────────────────────────────────────────
kill_port_processes 8080 "WhatsApp bridge"
kill_port_processes 8081 "middleware"
kill_port_processes 3000 "web agent"

# ── preflight ─────────────────────────────────────────────────────────────────
require_port_free 8080 "WhatsApp bridge"
require_port_free 8081 "Middleware"
require_port_free 3000 "Web agent"

# ── 1. bridge ─────────────────────────────────────────────────────────────────
log "${CYAN}Starting WhatsApp bridge...${RESET}"
(
  cd "$ROOT/whatsapp-bridge"
  PATH=/usr/local/go/bin:$PATH go run main.go 2>&1
) > "$LOGS/bridge.log" 2>&1 &
PIDS+=($!)
BRIDGE_PID=$!

# wait for bridge to be ready (listens on :8080)
for i in $(seq 1 30); do
  if nc -z 127.0.0.1 8080 2>/dev/null; then break; fi
  sleep 1
done
if ! nc -z 127.0.0.1 8080 2>/dev/null; then
  echo -e "${RED}Bridge failed to start. Check .logs/bridge.log${RESET}"
  cat "$LOGS/bridge.log"
  exit 1
fi
log "${GREEN}Bridge ready on :8080${RESET}"

# ── 2. middleware ─────────────────────────────────────────────────────────────
log "${CYAN}Starting middleware...${RESET}"
python3 "$ROOT/middleware.py" > "$LOGS/middleware.log" 2>&1 &
PIDS+=($!)

for i in $(seq 1 10); do
  if nc -z 127.0.0.1 8081 2>/dev/null; then break; fi
  sleep 1
done
if ! nc -z 127.0.0.1 8081 2>/dev/null; then
  echo -e "${RED}Middleware failed to start. Check .logs/middleware.log${RESET}"
  cat "$LOGS/middleware.log"
  exit 1
fi
log "${GREEN}Middleware ready on :8081${RESET}"

# ── 3. web agent ──────────────────────────────────────────────────────────────
log "${CYAN}Starting web agent...${RESET}"
(
  cd "$ROOT/llm_agent"
  uv run web.py 2>&1
) > "$LOGS/agent.log" 2>&1 &
PIDS+=($!)

for i in $(seq 1 20); do
  if nc -z 127.0.0.1 3000 2>/dev/null; then break; fi
  sleep 1
done
if ! nc -z 127.0.0.1 3000 2>/dev/null; then
  echo -e "${RED}Web agent failed to start. Check .logs/agent.log${RESET}"
  cat "$LOGS/agent.log"
  exit 1
fi
log "${GREEN}Web agent ready on :3000${RESET}"

# ── ready ─────────────────────────────────────────────────────────────────────
echo ""
echo -e "${BOLD}${GREEN}All services running.${RESET}"
echo -e "  Open ${BOLD}http://localhost:3000${RESET} in your browser."
echo -e "  Draft API ${BOLD}http://localhost:3000${RESET}"
echo ""
echo -e "  Logs: ${YELLOW}.logs/bridge.log  .logs/middleware.log  .logs/agent.log${RESET}"
echo -e "  Press ${BOLD}Ctrl+C${RESET} to stop everything."
echo ""

# ── tail all logs ─────────────────────────────────────────────────────────────
tail -f "$LOGS/bridge.log" "$LOGS/middleware.log" "$LOGS/agent.log" \
  | awk '
    /==> .*bridge/ { prefix = "\033[0;36m[bridge]    \033[0m"; next }
    /==> .*middleware/ { prefix = "\033[0;33m[middleware]\033[0m"; next }
    /==> .*agent/  { prefix = "\033[0;35m[agent]     \033[0m"; next }
    { print prefix " " $0 }
  '
