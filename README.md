# OutboundAI

Production-grade AI outbound voice calling SaaS platform. Dials phones via Vobiz SIP, connects to a Gemini Live real-time AI voice agent, books appointments, runs campaigns.

## Stack
Python 3.11 · LiveKit Agents 1.x · Gemini Live (`gemini-3.1-flash-live-preview`) · Vobiz SIP · FastAPI · Supabase · APScheduler · Chart.js · Docker / Coolify

## File map
```
agent.py              ← LiveKit worker — Gemini Live entrypoint
server.py             ← FastAPI backend + APScheduler
db.py                 ← Async Supabase ops
tools.py              ← 9 LLM function tools
prompts.py            ← System prompt template
start.sh              ← uvicorn :8000 + agent worker
Dockerfile
requirements.txt
supabase_schema.sql   ← Run once in Supabase SQL Editor
.env.example          ← Copy to .env and fill in
ui/index.html         ← Single-file dashboard (12 tabs)
```

## One-time setup

1. Run `supabase_schema.sql` in Supabase Dashboard → SQL Editor.
2. Copy `.env.example` → `.env` and fill `SUPABASE_URL` + `SUPABASE_SERVICE_KEY` at minimum.
3. `pip install -r requirements.txt`
4. `bash start.sh` (or use Docker).
5. Open http://localhost:8000 → Settings → fill all credentials → Save each section → click ⚡ Create SIP Trunk.
6. Test with a Single Call to your own number.

## Coolify deploy

1. New resource → connect GitHub → Dockerfile auto-detected.
2. Add all env vars from `.env.example`.
3. Set port to **8000**.
4. Deploy.

## Architecture rules (DO NOT change)
See spec; key ones:
- Dial-first pattern (`wait_until_answered=True` before `session.start`).
- Never `close_on_disconnect=True` with SIP — watch `participant_disconnected` manually.
- Full enum string: `EndSensitivity.END_SENSITIVITY_LOW`.
- All 3 silence configs: `SessionResumptionConfig(transparent=True)`, `ContextWindowCompressionConfig`, `RealtimeInputConfig`.
- Skip `generate_reply()` for `gemini-3.1-*` and `gemini-2.5-*` — they speak autonomously.
- FastAPI on port 8000 (agent worker reserves 8081 internally).

## Cost
≈ ₹1.20/min (realtime) = ₹2.40 for typical 2-min call.
