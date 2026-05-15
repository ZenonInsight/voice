#!/bin/bash
cd "$(dirname "$0")"

echo "Starting OutboundAI..."

# Load .env only if present — VPS environment variables always take precedence
if [ -f ".env" ]; then
    echo "Loading .env file (VPS env vars override any conflicts)..."
    set -a
    # shellcheck disable=SC1091
    source .env
    set +a
fi

echo "LiveKit  : ${LIVEKIT_URL}"
echo "Supabase : ${SUPABASE_URL}"
echo "Model    : ${GEMINI_MODEL:-gemini-3.1-flash-live-preview}"

echo "Starting FastAPI server on port 8000..."
uvicorn server:app --host 0.0.0.0 --port 8000 &
SERVER_PID=$!

# Propagate SIGTERM/SIGINT to both processes for clean shutdown
trap 'echo "Shutting down..."; kill $SERVER_PID 2>/dev/null; exit 0' SIGTERM SIGINT

sleep 3

echo "Starting LiveKit agent worker..."
python agent.py start
EXIT_CODE=$?

kill $SERVER_PID 2>/dev/null || true
exit $EXIT_CODE
