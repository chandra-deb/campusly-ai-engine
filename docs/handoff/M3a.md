# M3a handoff • Real `CAMS` Core Backend Integration (Backend-Only)

Scope: **Backend-only M3a** (`Campusly-Core` integration replacing `demo-core` and `DevMessagingTokenMinter` + `cams-h5` M3 frontend implementation guide). Zero source or migration changes in `campusly-ai-engine` or `campusly-messaging-engine`; `Campusly-Frontend` untouched (teammate implementing M2 + M3 guides).

**IMPLEMENTED, TESTED, and VERIFIED locally (OWNER ACCEPTANCE REQUIRED).**

## Git orientation across repositories

- **`Campusly-Core`:** task branch **`m3/core-ai-integration`** (branched from `grp-core-assistant` `d843b07`, **not merged or pushed** per `Campusly-Core/AGENTS.md`):
  - `c5c2620`: append-only migration `d4f8a1c3e209` (`messaging_groups` org/assistant/mode/sync columns, `messaging_group_activities`, per-group `ai_leader_notifications`), `MessagingTokenMinter.mint_agent_token()`, `app/ai/` dual Ed25519 auth/client/runtime/keyring, root-mounted `/ai-tools/v1/*`, `.env.example`, and `docker-compose.ai.yml`.
  - `e906cf6`: assistant enablement (`POST /api/messaging/groups/{cid}/assistant/enable`), eligible & linked activities (`GET /assistant/eligible-activities`, `POST/DELETE /groups/{cid}/activities`, `GET /activities/{id}/groups`), private viewer top activity bar (`GET /groups/{cid}/viewer-statuses`), all 9 frozen M2 Leader Panel proxy routes, review-hardened two-phase concurrency/privacy fixes, and `tests/test_ai/`.
- **`campusly-ai-engine`:** base branch **`grp-ai-engine`** (above accepted **`m2-verified`**), tagged **`m3a-verified`**:
  - Updated [core-ai-tools.md](../contracts/core-ai-tools.md), [m3a-core-integration.md](../decisions/m3a-core-integration.md), [frontend-m3-group-assistant-guide.md](../guides/frontend-m3-group-assistant-guide.md), [M3a evidence](../engineering/evidence/M3a.md), [roadmap.md](../engineering/roadmap.md), and this handoff.
- **`campusly-messaging-engine`:** untouched (`main`, `f8-verified`).
- **`Campusly-Frontend`:** untouched (`grp-h5-assistant`, `c1e65ad`).

## Reproduce

1. **Core backend tests (real PostgreSQL 15):**
   ```bash
   cd /home/reefat/stproject/Campusly-Core
   uv run python -m app.migrations graph
   TEST_POSTGRES_ADMIN_URL="postgresql://campusly_ai:campusly_ai@127.0.0.1:55432/postgres" \
     uv run pytest tests/test_ai/ tests/test_messaging/ tests/test_migration_safety.py \
     tests/test_migration_history.py tests/test_acting_president.py tests/test_deployment_migrations.py -v
   ```
   Observed at `e906cf6`: **58 passed, 0 failed** ([core-pytest-e906cf6.txt](../engineering/evidence/core-pytest-e906cf6.txt)).
2. **Cross-repo real `CoreClient` + bidirectional Ed25519 conformance:**
   Observed at `e906cf6`: `CROSS_REPO_CONTRACT_CONFORMANCE=PASS (all 6 /ai-tools/v1/* + bidirectional Ed25519 JWTs)` ([conformance-e906cf6.txt](../engineering/evidence/conformance-e906cf6.txt)).
3. **AI Engine static checks:**
   ```bash
   cd /home/reefat/stproject/campusly-ai-engine && make check
   ```
   Observed: exit `0`, 0 errors.

## Remaining risks & deferred items

- **Push notification delivery (`POST /ai-tools/v1/groups/{id}/notify-leaders`):** Explicitly deferred per owner direction; Core persists per-group `(group_id, idempotency_key)` rows in `ai_leader_notifications` and returns `204` without calling `webpushr_service`.
- **`agent_joined_seq` on existing groups:** Core registers `agent_joined_seq=0` and relies on Messaging Schema v6's `join_floor` start mode (`e.seq > joined_seq`) to avoid replaying pre-join messages.
- **M3b frontend & live 4-repo E2E:** Teammate implements [frontend-leader-panel-guide.md](../guides/frontend-leader-panel-guide.md) and [frontend-m3-group-assistant-guide.md](../guides/frontend-m3-group-assistant-guide.md) in `cams-h5`, followed by live 4-repo E2E using `Campusly-Core/docker-compose.ai.yml` and retiring `demo-core` + `DevMessagingTokenMinter` from the live path.

**OWNER ACCEPTANCE REQUIRED.**

## Recommended next step (M3b — after `cams-h5` frontend lands)

1. Hand [frontend-m3-group-assistant-guide.md](../guides/frontend-m3-group-assistant-guide.md) to the frontend teammate (alongside [frontend-leader-panel-guide.md](../guides/frontend-leader-panel-guide.md)).
2. After owner review, merge `Campusly-Core` `m3/core-ai-integration` into `grp-core-assistant`.
3. Boot the real 4-repo Compose stack (`campusly-messaging` + `CAMS` with `docker-compose.ai.yml` + `campusly-ai-engine` pointing `CAMPUSLY_AI_CORE_BASE_URL=http://127.0.0.1:8000` with `CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH` unset + `cams-h5`), verify live end-to-end flows, update [local-full-stack-setup.md](../guides/local-full-stack-setup.md), archive M3b evidence/handoff, and tag **`m3-verified`**.
