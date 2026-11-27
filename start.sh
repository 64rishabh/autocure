#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
#  Rift_AutoCure — start.sh  (Linux / macOS / WSL)
#
#  • kills anything already listening on our ports (8000/5000/5173)
#  • starts Python service (8000), Node backend (5000), Vite frontend (5173)
#  • health-checks each service and waits until Ctrl+C
#
#  Usage:  ./start.sh          # foreground (logs in your terminal)
#          ./start.sh --detach # background, logs to ./logs/*.log
# ─────────────────────────────────────────────────────────────────
set -u

ROOT="$(cd "$(dirname "$0")" && pwd)"
LOGDIR="$ROOT/logs"
DETACH=0
if [ "${1:-}" = "--detach" ]; then
  DETACH=1
elif [ "${1:-}" = "--kill" ]; then
  for p in 8000 5000 5173; do
    if command -v fuser >/dev/null 2>&1; then fuser -k "${p}/tcp" >/dev/null 2>&1 || true
    elif command -v lsof >/dev/null 2>&1; then for pid in $(lsof -t -i tcp:"$p" 2>/dev/null); do kill -9 "$pid" 2>/dev/null || true; done; fi
  done
  echo "Freed ports 8000/5000/5173."
  exit 0
fi

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; CYAN='\033[0;36m'; NC='\033[0m'
info()  { echo -e "${CYAN}ℹ $*${NC}"; }
ok()    { echo -e "${GREEN}✔ $*${NC}"; }
warn()  { echo -e "${YELLOW}⚠ $*${NC}"; }
fail()  { echo -e "${RED}✘ $*${NC}"; }

PY_PORT=8000
BE_PORT=5000
FE_PORT=5173

# ── 0. Kill previous processes on our ports ───────────────────────
kill_port() {
  local port="$1"
  if command -v fuser >/dev/null 2>&1; then
    fuser -k "${port}/tcp" >/dev/null 2>&1 || true
  elif command -v lsof >/dev/null 2>&1; then
    for pid in $(lsof -t -i tcp:"$port" 2>/dev/null); do kill -9 "$pid" 2>/dev/null || true; done
  else
    warn "Neither fuser nor lsof available — cannot free port $port"
    return
  fi
  if command -v fuser >/dev/null 2>&1 && fuser "${port}/tcp" >/dev/null 2>&1; then
    # fuser -k is async for some processes; give them a beat and double-check
    sleep 1
    fuser -k -9 "${port}/tcp" >/dev/null 2>&1 || true
  fi
}

echo -e "${CYAN}========================================${NC}"
echo -e "${CYAN}   Rift_AutoCure — start.sh${NC}"
echo -e "${CYAN}========================================${NC}\n"

info "Freeing ports ${PY_PORT}, ${BE_PORT}, ${FE_PORT} (killing stale processes)..."
for p in "$PY_PORT" "$BE_PORT" "$FE_PORT"; do
  kill_port "$p"
done
sleep 1
ok "Ports are free."

# ── 0b. Pre-flight checks ──────────────────────────────────────────
command -v node >/dev/null 2>&1 || { fail "Node.js not found. Install from https://nodejs.org"; exit 1; }
command -v python3 >/dev/null 2>&1 || command -v python >/dev/null 2>&1 || { fail "Python not found."; exit 1; }
command -v curl >/dev/null 2>&1 || fail "curl not found — health checks will be skipped."
docker info >/dev/null 2>&1 || warn "Docker not running — the heal sandbox needs Docker (USE_DOCKER=true)."

# LLM key sanity (mirrors /health/llm)
if [ -f "$ROOT/python-service/.env" ]; then
  if grep -qE "your_gemini_api_key_here|_placeholder_" "$ROOT/python-service/.env" 2>/dev/null; then
    warn "GEMINI_API_KEY (or another key) is still the placeholder in python-service/.env"
    warn "  get a free key from https://aistudio.google.com/app/apikey → set GEMINI_API_KEY"
  else
    ok "Gemini key detected (model default gemini-2.5-flash; OpenRouter dispatch is commented out in src/llm/client.py)"
  fi
else
  warn "python-service/.env missing — LLM features will be disabled."
fi

# ── helpers ────────────────────────────────────────────────────────
wait_for() { # url name tries
  local url="$1" name="$2" tries="${3:-30}" i=0
  command -v curl >/dev/null 2>&1 || return 0
  while [ $i -lt $tries ]; do
    if curl -sf "$url" >/dev/null 2>&1; then ok "$name healthy"; return 0; fi
    i=$((i + 1)); sleep 1
  done
  warn "$name did not respond at $url within ${tries}s — check logs"
  return 1
}

PIDS=()
cleanup() {
  echo ""
  info "Stopping services..."
  for pid in "${PIDS[@]:-}"; do kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
  ok "All services stopped."
  exit 0
}
trap cleanup SIGINT SIGTERM EXIT

mkdir -p "$LOGDIR"

# ── 1. Python service :8000 ────────────────────────────────────────
info "Starting Python service on http://localhost:${PY_PORT} ..."
if [ -x "$ROOT/python-service/.venv/bin/uvicorn" ]; then
  PY_CMD=("$ROOT/python-service/.venv/bin/uvicorn" src.main:app --host 0.0.0.0 --port "$PY_PORT")
elif command -v uv >/dev/null 2>&1 && [ -f "$ROOT/python-service/pyproject.toml" ]; then
  (cd "$ROOT/python-service" && uv sync --quiet) || warn "uv sync failed — continuing with existing env"
  PY_CMD=(uv run --project "$ROOT/python-service" uvicorn src.main:app --host 0.0.0.0 --port "$PY_PORT")
else
  warn "No .venv found in python-service — using system python"
  PY_CMD=(python3 -m uvicorn src.main:app --host 0.0.0.0 --port "$PY_PORT")
fi
if [ "$DETACH" -eq 1 ]; then
  (cd "$ROOT/python-service" && nohup "${PY_CMD[@]}" >"$LOGDIR/python-service.log" 2>&1 & echo $! > "$LOGDIR/python-service.pid")
else
  (cd "$ROOT/python-service" && "${PY_CMD[@]}") & PIDS+=($!)
fi
wait_for "http://localhost:${PY_PORT}/health" "Python service (:${PY_PORT})" 40

# ── 2. Node backend :5000 ─────────────────────────────────────────
info "Starting Node backend on http://localhost:${BE_PORT} ..."
if [ -d "$ROOT/backend/node_modules" ]; then
  BE_PRE=()
else
  warn "backend/node_modules missing — running npm install first"
  BE_PRE=(npm install --silent)
fi
if [ "$DETACH" -eq 1 ]; then
  (cd "$ROOT/backend" && "${BE_PRE[@]}" >/dev/null 2>&1; nohup node server.js >"$LOGDIR/backend.log" 2>&1 & echo $! > "$LOGDIR/backend.pid")
else
  (cd "$ROOT/backend" && "${BE_PRE[@]}"; node server.js) & PIDS+=($!)
fi
wait_for "http://localhost:${BE_PORT}/health" "Node backend (:${BE_PORT})" 30

# ── 3. Frontend :5173 ─────────────────────────────────────────────
info "Starting Vite frontend on http://localhost:${FE_PORT} ..."
if [ ! -d "$ROOT/frontend/node_modules" ]; then
  warn "frontend/node_modules missing — running npm install first"
  (cd "$ROOT/frontend" && npm install --legacy-peer-deps --silent) &
fi
if [ "$DETACH" -eq 1 ]; then
  (cd "$ROOT/frontend" && nohup npm run dev -- --host 0.0.0.0 --port "$FE_PORT" >"$LOGDIR/frontend.log" 2>&1 & echo $! > "$LOGDIR/frontend.pid")
else
  (cd "$ROOT/frontend" && npm run dev -- --host 0.0.0.0 --port "$FE_PORT") & PIDS+=($!)
fi
wait_for "http://localhost:${FE_PORT}" "Frontend (:${FE_PORT})" 40

# ── report ───────────────────────────────────────────────────────
echo ""
echo -e "${GREEN}========================================${NC}"
echo -e "${GREEN}   All services are running!${NC}"
echo -e "${GREEN}========================================${NC}"
echo -e "  ${CYAN}Frontend:       http://localhost:${FE_PORT}${NC}"
echo -e "  ${CYAN}Backend:        http://localhost:${BE_PORT}  (/health)${NC}"
echo -e "  ${CYAN}Python service: http://localhost:${PY_PORT}  (/health · /health/llm)${NC}"
echo ""
if [ "$DETACH" -eq 1 ]; then
  echo -e "  Detached mode — logs + .pid files in ${CYAN}$LOGDIR${NC}"
  echo -e "  Stop:  ${YELLOW}${ROOT}/start.sh --kill${NC}  (or: fuser -k ${PY_PORT}/tcp ${BE_PORT}/tcp ${FE_PORT}/tcp)"
  echo ""
  # Detached services are nohup'd system processes — don't kill them on script exit
  trap - EXIT
  exit 0
fi
echo -e "  Press ${YELLOW}Ctrl+C${NC} to stop all services."
echo ""
wait
