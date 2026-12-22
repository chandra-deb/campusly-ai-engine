# M3a handoff • Real `CAMS` Core Backend Integration (Backend-Only)

Scope: **Backend-only M3a** (`Campusly-Core` integration replacing `demo-core` and `DevMessagingTokenMinter`, prompt formatting alignment for `team`/`walk_in` activity modes in `campusly-ai-engine`, and `cams-h5` M3 frontend implementation guide). Zero database schema changes in `campusly-ai-engine` or `campusly-messaging`; `cams-h5` untouched (frontend M2 + M3 wiring handled separately).

**IMPLEMENTED, TESTED, and VERIFIED locally.**

## Git orientation across repositories

- **`Campusly-Core` (`CAMS`):** PR #111 on branch **`m3/core-ai-integration`** (targeting `grp-core-assistant`, above `d843b07`):
  - `c5c2620`: append-only migration `d4f8a1c3e209`, `MessagingTokenMinter.mint_agent_token()`, `app/ai/` dual Ed25519 auth/client/runtime/keyring, root-mounted `/ai-tools/v1/*`, `.env.example`, and `docker-compose.ai.yml`.
  - `e906cf6`: assistant enablement (`POST /api/messaging/groups/{cid}/assistant/enable`), eligible & linked activities (`GET /assistant/eligible-activities`, `POST/DELETE /groups/{cid}/activities`, `GET /activities/{id}/groups`), private viewer top activity bar (`GET /groups/{cid}/viewer-statuses`), all 9 frozen M2 Leader Panel proxy routes, and `tests/test_ai/`.
  - `29a80025`: `assistant_joined_seq` join-floor persistence from Messaging history on existing-group enablement, `assistant_last_mode` separation preserving `create_group` idempotency, multi-window check-in priority & canonical priority waitlist ranking in `get_viewer_statuses`, `FOR UPDATE` delete-vs-enable race fix, clean Messaging/AI rollback, `AI_ENGINE_ENABLED=False` fail-closed enablement, president-only org-wide enablement, manual-knowledge `activity_id` org validation, and real-PostgreSQL `NullPool` concurrency tests.
- **`campusly-ai-engine`:** PR #1 on branch **`m3a/core-backend-docs`** (targeting `grp-ai-engine`, above `m2-verified`):
  - `8f1611a`: format `"team"` capacity counts in teams and `"walk_in"` open-entry mode in `src/campusly_ai/agents/prompts.py` with unit coverage in `tests/agents/test_prompts.py`.
  - Docs/evidence commit: updated [core-ai-tools.md](../contracts/core-ai-tools.md), [m3a-core-integration.md](../decisions/m3a-core-integration.md), [frontend-m3-group-assistant-guide.md](../guides/frontend-m3-group-assistant-guide.md), [M3a evidence](../engineering/evidence/M3a.md), [roadmap.md](../engineering/roadmap.md), and this handoff.
- **`campusly-messaging`:** untouched (`main`, `f8-verified`).
- **`cams-h5`:** untouched (`grp-h5-assistant`).

## Reproduce

1. **Core backend tests (real PostgreSQL 15):**
   ```bash
   cd <Campusly-Core>
   uv run python -m app.migrations graph
   uv run python scripts/check_migration_history.py --base origin/grp-core-assistant --require-clean
   TEST_POSTGRES_ADMIN_URL="postgresql://campusly_ai:campusly_ai@127.0.0.1:55432/postgres" \
     uv run pytest tests/test_ai/ tests/test_messaging/ tests/test_migration_safety.py \
     tests/test_migration_history.py tests/test_acting_president.py tests/test_deployment_migrations.py -v
   ```
   Observed at `29a80025`: **61 passed, 0 failed** ([core-pytest-29a80025.txt](../engineering/evidence/core-pytest-29a80025.txt)).
2. **Cross-repo real `CoreClient` + bidirectional Ed25519 conformance:**
   Observed at `Campusly-Core` `29a80025` + `campusly-ai-engine` `8f1611a` over real loopback TCP: all 6 `/ai-tools/v1/*` endpoints and bidirectional Ed25519 JWTs passed ([conformance-29a80025.txt](../engineering/evidence/conformance-29a80025.txt)).
3. **AI Engine checks & tests:**
   ```bash
   cd <campusly-ai-engine> && make check && make verify
   ```
   Observed at `8f1611a`: `ruff check`, `ruff format --check`, strict `pyright` (`0 errors`), and **99 passed, 1 skipped** ([check-8f1611a.txt](../engineering/evidence/check-8f1611a.txt), [verify-8f1611a.txt](../engineering/evidence/verify-8f1611a.txt)).

## Remaining risks & deferred items

- **Push notification delivery (`POST /ai-tools/v1/groups/{id}/notify-leaders`):** Deferred until a push notification provider is chosen; Core persists per-group `(group_id, idempotency_key)` rows in `ai_leader_notifications` and returns `204` without calling `webpushr_service`.
- **Outage-deferred group registration sweep (M3b):** When AI Engine is offline during `create_group` or `enable_assistant`, `assistant_synced_at` stays `NULL` until the first `/assistant/*` call (or `create_group` replay) triggers lazy sync; until then, `F8Consumer` drops incoming events for the unregistered room. Add a periodic background sync sweep for `assistant_enabled=True AND assistant_synced_at IS NULL` in M3b.
- **M3b frontend & live 4-repo E2E:** Complete [frontend-leader-panel-guide.md](../guides/frontend-leader-panel-guide.md) and [frontend-m3-group-assistant-guide.md](../guides/frontend-m3-group-assistant-guide.md) in `cams-h5`, then boot the real 4-repo Compose stack (`campusly-messaging` + `CAMS` with `docker-compose.ai.yml` + `campusly-ai-engine` with `CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH` unset + `cams-h5`), update [local-full-stack-setup.md](../guides/local-full-stack-setup.md), and archive M3b evidence.
