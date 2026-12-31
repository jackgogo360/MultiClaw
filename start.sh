#!/bin/bash
set -e

cd "$(dirname "$0")"

# Ports
BACKEND_PORT=15800
FRONTEND_PORT=5173
FRONTEND_URL="http://localhost:$FRONTEND_PORT"
LOG_DIR="${MULTICLAW_LOG_DIR:-$HOME/.multiclaw/logs}"
LOG_FILE="$LOG_DIR/multiclaw.log"

# Preflight checks so startup fails fast with actionable instructions
if [ -z "${MULTICLAW_AUTH_JWT_SIGNING_KEY:-}" ] && ! grep -Eq '^\s*jwt_signing_key_file\s*=\s*"[^"]+"' multiclaw.toml 2>/dev/null; then
    echo "[error] MULTICLAW_AUTH_JWT_SIGNING_KEY is not set (and auth.jwt_signing_key_file is empty)." >&2
    echo "        See README.md / docs/getting-started.md to export dev keys before running ./start.sh." >&2
    exit 1
fi

if ! uv run multiclaw db check >/dev/null 2>&1; then
    echo "[warn] Database is not initialized or not at Alembic head. Run: uv run multiclaw db upgrade" >&2
fi

# Kill any existing processes on our ports
if command -v lsof >/dev/null 2>&1; then
    lsof -ti:$BACKEND_PORT | xargs kill -9 2>/dev/null || true
    lsof -ti:$FRONTEND_PORT | xargs kill -9 2>/dev/null || true
fi

mkdir -p "$LOG_DIR"
touch "$LOG_FILE"

echo "=== Starting MultiClaw (dev mode) ==="

# Start backend
echo "[backend] Starting on http://localhost:$BACKEND_PORT"
uv run uvicorn multiclaw.server:app --host 0.0.0.0 --port $BACKEND_PORT --reload &
BACKEND_PID=$!
echo "[backend] PID: $BACKEND_PID"

# Start frontend Vite dev server
echo "[frontend] Starting on http://localhost:$FRONTEND_PORT"
(cd frontend && exec npx vite --host 0.0.0.0 --port $FRONTEND_PORT) &
FRONTEND_PID=$!
echo "[frontend] PID: $FRONTEND_PID"

# Save PIDs for stop.sh
echo "$BACKEND_PID" > /tmp/multiclaw-backend.pid
echo "$FRONTEND_PID" > /tmp/multiclaw-frontend.pid

sleep 2
if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
    echo "[error] Backend process exited early. Check $LOG_FILE" >&2
    rm -f /tmp/multiclaw-backend.pid
    exit 1
fi
if ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
    echo "[error] Frontend process exited early." >&2
    rm -f /tmp/multiclaw-frontend.pid
    exit 1
fi

echo ""
echo "=== MultiClaw is running ==="
echo "  Frontend: $FRONTEND_URL"
echo "  Backend:  http://localhost:$BACKEND_PORT"
echo "  Logs:     $LOG_FILE"

# Auto-open browser only on desktop sessions
if [ "$(uname -s)" = "Darwin" ]; then
    open "$FRONTEND_URL" 2>/dev/null || true
elif [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$FRONTEND_URL" 2>/dev/null || true
fi

echo ""
echo "=== Tailing backend log in 3 seconds ==="
sleep 3
tail -f "$LOG_FILE"
