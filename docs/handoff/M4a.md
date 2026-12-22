# M4a handoff • DM Draft Reply, Activity-Edit Rechecks, Retention & F8 Resync Hardening (Backend-Only)

Scope: **Backend-only M4a** across `campusly-ai-engine` (append-only Alembic migration `0003_m4_recheck_retention`) and `Campusly-Core` (zero Core Alembic migrations), plus the `cams-h5` M4 DM Draft Reply implementation guide for post-M3b frontend wiring. `cams-h5` and `campusly-messaging` remain untouched so parallel M3b frontend work proceeds without conflict.

**IMPLEMENTED, TESTED, and VERIFIED locally.** (Pending owner review, PR/merge, and M4b frontend/4-repo E2E after M3b.)

## Git orientation across repositories

- **`campusly-ai-engine`:** branch **`m4/ai-engine-backend`** (branched from `grp-ai-engine` `07cce04`, post-PR #1):
  - `83a92de`: append-only migration `0003_m4_recheck_retention`, synchronous zero-DM-persistence `POST /v1/draft-reply` (org/sibling isolation, actor rate-limiter with periodic eviction, concurrency gate, `Cache-Control: no-store`, isolated OpenCode session headers), `POST /v1/activities/{activity_id}/recheck-conflicts` + durable coalesced `activity_recheck` worker (canonical lock order, auto-resolve/open/refresh/reopen, dismissed-version suppression), batched `FOR UPDATE SKIP LOCKED` retention sweeps (`processed_events` & terminal `runs`), hardened F8 `410 cursor_expired` recovery (`needs_resync`, batch contiguity, strict pre-reset abort, post-reset gap + redaction catch-up, 15-min stale-question guard) + live unmodified `campusly-messaging` Schema v6 `410` E2E test, `GET /readyz`, low-cardinality `GET /metrics`, non-root `Dockerfile` + `.dockerignore`, and `compose.prod.yaml`.
  - `31af467`: fail-closed `needs_resync` guards across `POST /v1/draft-reply` (`503 draft_unavailable` when any participating or same-org group has `needs_resync=True`, re-checked inside knowledge-read sessions), `claim_next` run leasing, and `run_activity_recheck` / chat runs (`GroupResyncInProgressError` deferred cleanly via `defer_for_resync` without burning attempts or mutating escalations).
  - Docs/evidence commits: updated [engine-api.md](../contracts/engine-api.md), [m4a-draft-recheck-hardening.md](../decisions/m4a-draft-recheck-hardening.md), [frontend-m4-draft-reply-guide.md](../guides/frontend-m4-draft-reply-guide.md), [M4a evidence](../engineering/evidence/M4a.md) + raw outputs, [roadmap.md](../engineering/roadmap.md), and this handoff.
- **`Campusly-Core` (`CAMS`):** branch **`m4/core-ai-backend`** (branched from `grp-core-assistant` `8eb1775`, post-PR #111; zero schema migrations):
  - `bd4547b`: paginated `MessagingEngineClient.list_user_group_conversations()`, `AIEngineClient` `draft_reply` / `recheck_activity_conflicts` / `update_group_settings`, `GET /api/messaging/assistant/led-groups`, `POST /api/messaging/assistant/draft-reply` (live leader check, 50-group cap, lazy sync + single `409 group_not_synced` self-heal, sliding-window rate limit, upstream error sanitization), `_NoStoreMessagingHeadersMiddleware` (`Cache-Control: no-store` on all responses including errors), non-blocking post-commit activity-edit conflict re-check hooks across all 7 public-fact edit routes (including `correct_team_schedule`, closing autobegun read transactions before HTTP and sending SHA-256 `pub-*` `activity_version` from `build_public_activity()`), APScheduler outage-deferred group sync sweep (`sweep_unsynced_assistant_groups` with `FOR UPDATE` delete compensation and mode reconciliation), and real-PostgreSQL + `NullPool` barrier tests in `tests/test_ai/test_m4_draft_recheck_sweep.py`.
  - `76dbd481`: unconditional `PATCH /v1/groups/{id}/settings` mode reconciliation before setting `assistant_synced_at` in `sweep_unsynced_assistant_groups` and `_sync_ai_group_for_proxy` (preserving AI Engine's idempotent `PUT` contract on existing rows), faithful idempotent `PUT` test doubles, and regression coverage for retry and proxy lazy sync.
- **`campusly-messaging`:** untouched (`main`, `f8-verified`; compiled read-only during AI Engine's live `410` E2E test).
- **`cams-h5`:** untouched (`grp-h5-assistant`).

## Reproduce

1. **AI Engine checks & full real-PostgreSQL + live-Messaging `410` suite:**
   ```bash
   cd <campusly-ai-engine>
   uv run ruff check . && uv run ruff format --check . && uv run pyright
   uv run pytest -v
   ```
   Observed at `31af467`: `All checks passed!`, `112 files already formatted`, `0 errors, 0 warnings, 0 informations`, and **117 passed, 1 skipped** in `51.59s` ([check-31af467.txt](../engineering/evidence/check-31af467.txt), [verify-31af467.txt](../engineering/evidence/verify-31af467.txt)).
2. **Core migration safety & real-PostgreSQL AI/messaging suite:**
   ```bash
   cd <Campusly-Core>
   uv run python -m app.migrations graph
   uv run python scripts/check_migration_history.py --base origin/grp-core-assistant --require-clean
   TEST_POSTGRES_ADMIN_URL="postgresql://campusly_ai:campusly_ai@127.0.0.1:55432/postgres" \
     uv run pytest tests/test_ai/ tests/test_messaging/ tests/test_migration_safety.py tests/test_migration_history.py -v
   ```
   Observed at `76dbd481`: migration graph valid (`21 revisions, head d4f8a1c3e209`), migration history clean, **60 passed, 0 failed** in `72.99s` ([core-pytest-m4a-76dbd481.txt](../engineering/evidence/core-pytest-m4a-76dbd481.txt)).
3. **Live inter-process Core <-> AI Engine loopback TCP conformance:**
   Observed at `Campusly-Core` `76dbd481` + `campusly-ai-engine` `31af467`: **9/9 checks passed** (`M4A_CROSS_REPO_CONTRACT_CONFORMANCE=PASS`, [conformance-m4a-76dbd481.txt](../engineering/evidence/conformance-m4a-76dbd481.txt)).

## Remaining risks & deferred items

- **Frontend M4b (`cams-h5`):** Hand [frontend-m4-draft-reply-guide.md](../guides/frontend-m4-draft-reply-guide.md) to the frontend teammate once M3b lands on `grp-h5-assistant`.
- **Activity edits during an AI Engine outage:** Core's activity-edit recheck trigger is best-effort (`2s` timeout, non-blocking) so Core writes never fail when AI Engine is down; edits committed during an AI outage won't re-check stale conflicts until a later edit or manual Leader Panel action (a durable Core outbox can be added later if needed).
- **Container & live 4-repo E2E:** Run `docker build` / `compose.prod.yaml` smoke and full 4-repo live E2E (`CAMS` + `campusly-messaging` + `campusly-ai-engine` + `cams-h5`, plus optional `CAMPUSLY_AI_LIVE_LLM_TEST=1`) once M3b and M4b frontend work land.
- **Push notification delivery (`notify-leaders`):** Still deferred until a push provider is chosen.
