# Campusly AI Engine

Durable group assistant service for Campusly, built directly against the frozen **Messaging Schema v6 (F8)** durable event consumption contract.

## Architecture

- **API (`python -m campusly_ai api`)**: Internal FastAPI service authenticated with Core→AI Ed25519 JWTs (`aud: campusly-ai-v1`) for group registration and deletion (`/v1/groups/{group_id}`).
- **Worker (`python -m campusly_ai worker`)**:
  - **Intake**: Multi-room `agent` principal F8 durable consumer (`/v1/subscriptions*`, `events:consume`, `kind == "agent"`) keyed by `agent_sub`, with cursor polling kept behind the same intake handler as a fallback (`CAMPUSLY_AI_INTAKE_TRANSPORT=poll`).
  - **Deduplication & queue**: Transactional `(subscription_id, event_id)` deduplication (`processed_events`) plus PostgreSQL leased/fenced `runs` queue (`FOR UPDATE SKIP LOCKED`, smart coalescing, per-group serialization).
  - **Runs**: Grounded student question answering (`reply_to_seq` + `cams-h5`-aligned bounded JSON `metadata` + plain `text` fallback) and silent leader-statement learning (with redaction retraction, separate conflict tracking, and same-org cross-group activity knowledge sharing).
- **Demo Core stub (`python -m campusly_ai demo-core`)**: Local `/ai-tools/v1/*` server seeded with realistic Campusly demo activities (*Code Sprint 2026*, *Code Sprint Finals*, *Debate Cup*) for manual UI testing in `cams-h5`.

## Quick Start

### 1. Start PostgreSQL & run migrations

```bash
docker compose up -d --wait db
uv sync
uv run alembic upgrade head
```

### 2. Configure `.env`

Copy `.env.example` (or append to your existing `.env`) and set your LLM credentials:

```bash
CAMPUSLY_AI_LLM_BASE_URL=https://opencode.ai/inference/go/openai/v1
CAMPUSLY_AI_LLM_API_KEY=<your-opencode-go-key>
CAMPUSLY_AI_LLM_MODEL=deepseek-v4.1-flash
```

### 3. Run automated verification

```bash
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest -v
```

### 4. Opt-in live DeepSeek smoke test

```bash
CAMPUSLY_AI_LIVE_LLM=1 uv run pytest tests/agents/test_gateway.py -m live -v
```

### 5. Run locally alongside Messaging & `cams-h5`

```bash
# Terminal 1 — Demo Core AI-tools stub (port 8096)
uv run python -m campusly_ai demo-core --port 8096

# Terminal 2 — AI Engine internal API (port 8095)
uv run python -m campusly_ai api

# Terminal 3 — AI Engine F8 consumer & worker
uv run python -m campusly_ai worker
```
