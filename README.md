# Campusly AI Engine

A standalone Python (`asyncio` + FastAPI + SQLAlchemy 2.x + `asyncpg`) group assistant service for Campusly, built directly against the frozen **Messaging Schema v6 (F8)** durable event consumption contract (`campusly-messaging`) and Campusly Core's strict allowlisted `/ai-tools/v1/*` contract.

M0 aligned the design spec, implementation plan, and structured `cams-h5` metadata contract to Messaging Schema v6. M1 implements the complete standalone engine on base branch **`grp-ai-engine`**: multi-room `agent` principal durable intake (`/v1/subscriptions*`, `events:consume`, `kind == "agent"`) with cursor-polling fallback, transactional `(subscription_id, event_id)` deduplication, a PostgreSQL leased/fenced `runs` queue (`FOR UPDATE SKIP LOCKED`, smart per-sender coalescing, per-group serialization, redaction cancellation), dual-direction Ed25519 JWT auth, chatter-first triggers, a Pydantic AI OpenAI-compatible gateway (tested with OpenCode Go `deepseek-v4.1-flash`), deterministic grounding/privacy validators (`validate_answer`, `validate_knowledge`, `build_message_metadata` enforcing Messaging's strict Schema v6 metadata bounds), grounded student question runs, silent leader-statement learning with org-scoped cross-group knowledge sharing and conflict propagation, and a seeded local `demo-core` stub. M1 is implemented, tested, and locally verified at `28c9469`; **owner acceptance and teach-back remain separate and pending**.

## Quick start (local verification)

Prerequisites: Python 3.12 or 3.13 (`>=3.12,<3.14`), [`uv`](https://docs.astral.sh/uv/), `make`, and Docker Engine with Compose v2+.

```bash
cd ~/Projects/campusly-ai-engine
uv sync
make check    # ruff check, ruff format --check, strict pyright (no DB required)
make verify   # check + Postgres 15 up + Alembic upgrade + full pytest suite (83 tests)
make down     # stop DB container (preserves volume; use `make reset` to wipe volume)
```

On base branch `grp-ai-engine` (or `main`), `Makefile` uses Compose project `campusly-ai-engine` (matching `docker compose up -d db`); on any task branch it derives a branch-scoped project name (`campusly-ai-engine-<branch>`, check with `make project`) so each branch isolates its PostgreSQL volume. Run `make down` before switching branches on the default loopback port `127.0.0.1:55432`.

### Opt-in live LLM smoke test

Configure `.env` from `.env.example` with your OpenCode Go API key (or another OpenAI-compatible endpoint):

```bash
cp .env.example .env
# Set CAMPUSLY_AI_LLM_API_KEY=<your-key>
make verify-live
```

### Full 4-repo live stack (Messaging Schema v6 + CAMS + AI Engine + `cams-h5`)

For complete setup, key generation, demo group provisioning, live F8 smoke testing, and browser walkthrough instructions across all four repositories, follow [docs/guides/local-full-stack-setup.md](docs/guides/local-full-stack-setup.md).

To run the three engine processes locally once configured:

```bash
# Terminal 1 — Demo Core AI-tools stub (port 8096)
uv run python -m campusly_ai demo-core --port 8096 --config .local/demo-core.json

# Terminal 2 — Core -> AI internal FastAPI server (port 8095)
uv run python -m campusly_ai api

# Terminal 3 — F8 durable consumer & run worker
uv run python -m campusly_ai worker
```

## Find a responsibility

| Location | Responsibility |
| --- | --- |
| `src/campusly_ai/__main__.py`, `worker.py`, `deps.py`, `settings.py`, `dev_demo.py` | CLI entrypoints (`api`, `worker`, `demo-core`), runtime dependency wiring, typed `CAMPUSLY_AI_*` settings, and seeded local Core AI-tools stub. |
| `src/campusly_ai/auth/` | Core→AI Ed25519 JWT verification (`campusly-ai-v1`), AI→Core Ed25519 signing (`campusly-core-ai-tools-v1`), and local dev `messaging+jwt` agent token minter (temporary until M3). |
| `src/campusly_ai/api/` | FastAPI application factory, `/healthz`, and Core→AI group registration/deletion routes (`/v1/groups/{group_id}`). |
| `src/campusly_ai/db/`, `migrations/` | SQLAlchemy 2.x ORM models, async session factory, and append-only Alembic migrations (`0001_initial`). |
| `src/campusly_ai/messaging/` | Strict Schema v6 message/tombstone/subscription Pydantic models, client-side metadata bounds validator, and async HTTP client covering room operations plus all 11 `/v1/subscriptions*` routes. |
| `src/campusly_ai/intake/` | Multi-room `agent_sub` F8 durable consumer (dedupe, redaction retraction, lifecycle events, `410 cursor_expired` resync+reset), cursor-poller fallback, shared intake handler, and chatter-first trigger rules. |
| `src/campusly_ai/execution/` | PostgreSQL leased/fenced `runs` queue (`FOR UPDATE SKIP LOCKED`, smart per-sender coalescing, per-group serialization, redaction cancellation, exponential backoff). |
| `src/campusly_ai/core/` | Strict `extra="forbid"` Core AI-tools HTTP client and per-`agent_sub` `AgentTokenCache`. |
| `src/campusly_ai/knowledge/` | Active local and same-org activity knowledge CRUD, redaction retraction, escalation ledger, and org-scoped open conflict queries (`open_org_conflicts_touching`). |
| `src/campusly_ai/agents/` | Trusted context assembly, untrusted-message prompt rendering, Pydantic AI OpenCode Go gateway, deterministic `validate_answer`/`validate_knowledge`/`build_message_metadata`, `question_run`, and silent `leader_run`. |
| `tests/` | Real-PostgreSQL schema/queue/store/intake/API/E2E tests plus strict fakes (`tests/fakes/`) and opt-in live DeepSeek smoke test. |
| `docs/engineering/` | [Constitution](docs/engineering/constitution.md), [roadmap & task briefs](docs/engineering/roadmap.md), and SHA-pinned verification evidence ([M1 evidence](docs/engineering/evidence/M1.md)). |
| `docs/decisions/`, `docs/contracts/` | [Founding decisions](docs/decisions/foundation.md), [Core AI-tools contract](docs/contracts/core-ai-tools.md), and [Engine API & metadata contract](docs/contracts/engine-api.md). |
| `docs/handoff/`, `docs/reports/`, `docs/experiments/` | [M1 handoff](docs/handoff/M1.md), [living technical report](docs/reports/group-ai-engine.md), and [proposed evaluation protocol](docs/experiments/protocol.md). |
| `docs/blogs/`, `docs/learning/`, `docs/guides/` | Problem-oriented essay ([Why LLM output is untrusted input](docs/blogs/llm-output-is-untrusted.md)), story-driven [field guide](docs/learning/field-guide.md) & [Chapter 1](docs/learning/01-f8-intake-queue-and-grounding.md), and [local 4-repo setup guide](docs/guides/local-full-stack-setup.md). |
| `docs/specs/`, `docs/superpowers/` | Product design specs ([group assistant v1](docs/specs/2026-12-13-group-assistant-design.md), long-range design, Core change list) and implementation plans. |

Begin a contribution with [AGENTS.md](AGENTS.md) (base branch: **`grp-ai-engine`**; immutable milestone checkpoints are tagged `<milestone>-verified`, starting with `m1-verified`, while long-form report, blog, teaching, and evaluation expansions are deferred until after core development completes). For M1 review, start with the [M1 handoff](docs/handoff/M1.md), [founding decisions](docs/decisions/foundation.md), [M1 verification evidence](docs/engineering/evidence/M1.md), [Engine API & metadata contract](docs/contracts/engine-api.md), [Why LLM output is untrusted input](docs/blogs/llm-output-is-untrusted.md), and [Chapter 1 of the learning pack](docs/learning/01-f8-intake-queue-and-grounding.md) (indexed from the [field guide](docs/learning/field-guide.md)).
