#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
#  Rift_AutoCure — One-command launcher (Linux / macOS / WSL)
#  Starts all 3 services: Python (8000) → Backend (5000) → Frontend (5173)
# ─────────────────────────────────────────────────────────────────
set -e

ROOT="$(cd "$(dirname "$0")" && pwd)"
GREEN='\033[0;32m'; YELLOW='\033[1;33m'; RED='\033[0;31m'; CYAN='\033[0;36m'; NC='\033[0m'

info()  { echo -e "${CYAN}ℹ $*${NC}"; }
ok()    { echo -e "${GREEN}✔ $*${NC}"; }
warn()  { echo -e "${YELLOW}⚠ $*${NC}"; }
fail()  { echo -e "${RED}✘ $*${NC}"; }

echo -e "${CYAN}========================================${NC}"
echo -e "${CYAN}   Rift_AutoCure — Starting All Services${NC}"
echo -e "${CYAN}========================================${NC}\n"

# ── Pre-flight checks ────────────────────────────────────────────
command -v node >/dev/null 2>&1 || { fail "Node.js not found. Install from https://nodejs.org"; exit 1; }
command -v python3 >/dev/null 2>&1 || command -v python >/dev/null 2>&1 || { fail "Python not found."; exit 1; }
command -v uv >/dev/null 2>&1 || warn "uv not found — will try pip for python-service."
docker info >/dev/null 2>&1 || warn "Docker not running — tests will fallback to USE_DOCKER=false if set."

# Check LLM API keys
if [ -f "$ROOT/python-service/.env" ]; then
  PROVIDER=$(grep -E "^LLM_PROVIDER=" "$ROOT/python-service/.env" 2>/dev/null | cut -d= -f2 | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
  PROVIDER=${PROVIDER:-gemini}
  if [ "$PROVIDER" = "openrouter" ]; then
    if grep -q "your_openrouter_key_here" "$ROOT/python-service/.env" 2>/dev/null; then
      warn "OPENROUTER_API_KEY is still placeholder in python-service/.env"
      warn "Get your free key from https://openrouter.ai/keys → set OPENROUTER_API_KEY + OPENROUTER_MODEL"
    else
      MODEL=$(grep -E "^OPENROUTER_MODEL=" "$ROOT/python-service/.env" 2>/dev/null | cut -d= -f2 | tr -d '[:space:]')
      info "LLM provider: openrouter (model: ${MODEL:-google/gemma-4-31b-it:free})"
    fi
  else
    if grep -q "your_gemini_api_key_here" "$ROOT/python-service/.env" 2>/dev/null; then
      warn "GEMINI_API_KEY is still placeholder in python-service/.env"
      warn "Edit it with your real key from https://aistudio.google.com/app/apikey"
      warn "Or switch to OpenRouter: set LLM_PROVIDER=openrouter in python-service/.env"
    fi
  fi
else
  warn "python-service/.env not found — create it from python-service/.env.example"
fi

# ── Cleanup handler ──────────────────────────────────────────────
PIDS=()
cleanup() {
  echo ""
  info "Shutting down services..."
  for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
  ok "All services stopped."
  exit 0
}
trap cleanup SIGINT SIGTERM

# ── 1. Python service (port 8000) ─────────────────────────────────
info "Starting Python service on http://localhost:8000 ..."
if command -v uv >/dev/null 2>&1 && [ -f "$ROOT/python-service/pyproject.toml" ]; then
  (cd "$ROOT/python-service" && uv sync --quiet 2>&1 | tail -3 && uv run uvicorn src.main:app --host 0.0.0.0 --port 8000 --reload) &
else
  (cd "$ROOT/python-service" && pip install -q -r requirements.txt 2>&1 | tail -3; python3 -m uvicorn src.main:app --host 0.0.0.0 --port 8000 --reload) &
fi
PIDS+=($!)
sleep 3
if curl -sf http://localhost:8000/health >/dev/null 2>&1; then
  ok "Python service healthy (http://localhost:8000)"
else
  warn "Python service not yet responding — check logs above (may need GEMINI_API_KEY)"
fi

# ── 2. Backend (port 5000) ────────────────────────────────────────
info "Starting Backend on http://localhost:5000 ..."
(cd "$ROOT/backend" && npm install --silent 2>&1 | tail -2; node server.js) &
PIDS+=($!)
sleep 2
if curl -sf http://localhost:5000/health >/dev/null 2>&1; then
  ok "Backend healthy (http://localhost:5000)"
else
  warn "Backend not yet responding — check logs"
fi

# ── 3. Frontend (port 5173) ──────────────────────────────────────
info "Starting Frontend on http://localhost:5173 ..."
(cd "$ROOT/frontend" && npm install --legacy-peer-deps --silent 2>&1 | tail -2; npm run dev -- --host 0.0.0.0 --port 5173) &
PIDS+=($!)

sleep 3
echo ""
echo -e "${GREEN}========================================${NC}"
echo -e "${GREEN}   All services are running!${NC}"
echo -e "${GREEN}========================================${NC}"
echo -e "  ${CYAN}Frontend:       http://localhost:5173${NC}"
echo -e "  ${CYAN}Backend:        http://localhost:5000  (/health)${NC}"
echo -e "  ${CYAN}Python Service: http://localhost:8000  (/health)${NC}"
echo ""
echo -e "  Press ${YELLOW}Ctrl+C${NC} to stop all services."
echo ""

# Wait for any child to exit (or Ctrl+C)
wait
