# M3a local verification • 22 December 2026

Backend-only real `Campusly-Core` integration replacing `demo-core` and `DevMessagingTokenMinter`, plus prompt formatting alignment in `campusly-ai-engine` for `team` and `walk_in` activity modes (zero AI Engine database schema changes).

- **`Campusly-Core`:** branch `m3/core-ai-integration` (branched from `grp-core-assistant` `d843b07`), verified commit **`29a80025`** (`29a80025a885193a9123d88dcf85fd02769530e3`; commits: `c5c2620`, `e906cf6`, `29a80025`).
- **`campusly-ai-engine`:** branch `m3a/core-backend-docs` (branched from `grp-ai-engine` `a7f4814` above `m2-verified`), verified code commit **`8f1611a`** (`8f1611af3aa2e39e5f871c4acab41d3e876fc7c0`; `prompts.py` + `tests/agents/test_prompts.py`, zero migration changes).
- **Environment:** Linux x86_64; `Campusly-Core` `.venv` Python 3.14.3 (`pytest 9.0.1`), `campusly-ai-engine` `.venv` Python 3.13.17 (`pytest 9.2.0`, `ruff 0.17.8`, `pyright 1.1.414`), real PostgreSQL 15.16 (`127.0.0.1:55432` via `TEST_POSTGRES_ADMIN_URL`).

| Command | Scope and observed outcome |
| --- | --- |
| `Campusly-Core`: `python -m app.migrations graph` & `scripts/check_migration_history.py --base origin/grp-core-assistant --require-clean` | Exit `0`. `Migration graph valid: 21 revisions, head d4f8a1c3e209`; `Migration history check passed`. [Exact output](core-pytest-29a80025.txt). |
| `Campusly-Core`: `TEST_POSTGRES_ADMIN_URL=... pytest tests/test_ai/ tests/test_messaging/ tests/test_migration_safety.py tests/test_migration_history.py tests/test_acting_president.py tests/test_deployment_migrations.py -v` | Exit `0`. **61 passed, 0 failed** against disposable real PostgreSQL 15 databases migrated through `d4f8a1c3e209` (`15/15` AI integration & `NullPool` barrier concurrency tests, `15/15` messaging & concurrency tests, `19/19` migration safety/history tests, `12/12` acting president & deployment migration tests). [Exact output](core-pytest-29a80025.txt). |
| Cross-repo inter-process contract conformance (`Campusly-Core` `29a80025` FastAPI on loopback TCP + `campusly-ai-engine` `8f1611a` real `CoreClient` `extra="forbid"`, `sign_ai_token`, `AgentTokenCache`, `verify_core_token`) | Exit `0`. **7/7 checks passed** (`CROSS_REPO_CONTRACT_CONFORMANCE=PASS`). [Exact output](conformance-29a80025.txt). |
| `campusly-ai-engine`: `ruff check . && ruff format --check . && pyright` | Exit `0`. `All checks passed!`, `97 files already formatted`, `0 errors, 0 warnings, 0 informations`. [Exact output](check-8f1611a.txt). |
| `campusly-ai-engine`: `pytest -v` | Exit `0`. **99 passed, 1 skipped** (opt-in live LLM smoke test) in **25.69s**. [Exact output](verify-8f1611a.txt). |

## What was TESTED and OBSERVED

- **Dual Ed25519 auth & fail-closed config (`tests/test_ai/test_ai_tokens_and_config.py` — 6/6):**
  - `app.ai.keyring` generates `0600` PKCS#8 private PEM and `0644` SPKI `<kid>.pem`.
  - `MessagingTokenMinter.mint_agent_token()` mints valid `messaging+jwt` `kind="agent"` tokens (`events:consume history send members:read`, `TTL <= 600s`) while forbidding `events:consume` on both human and service tokens.
  - `CoreToAITokenMinter` and `AIToCoreTokenVerifier` enforce `EdDSA`, known `kid`, exact `iss`/`aud`, strict int `iat`/`exp`, `±5s` skew, and `<= 300s` inbound / `<= 600s` outbound lifetimes; invalid keys/configs fail closed with zero secret echo; all `/ai-tools/v1/*` routes return `503` when `AI_ENGINE_ENABLED=False`.
- **Root-mounted `/ai-tools/v1/*` & C5 privacy allowlist (`tests/test_ai/test_ai_tools_api.py` — 3/3):**
  - Full auth/scope matrix (`401 unauthorized`, `403 forbidden`, case-insensitive `Bearer` header, `message` included).
  - `POST /ai-tools/v1/agents/{sub}/credential` (`Cache-Control: no-store`, active orgs only, `404` for inactive/malformed).
  - `GET /ai-tools/v1/groups/{id}` returns live Messaging human managers + linked `PUBLISHED/ACTIVE/COMPLETED` activities only (excludes drafts and casual groups).
  - `GET /ai-tools/v1/activities/{id}/public` enforces exact 16-key allowlist (zero `reviewer_emails`, `questionnaire_schema`, or student records), maps `INDIVIDUAL`/`TEAM`/`WALK_IN` capacities accurately, excludes cancelled sessions, and returns `404` for `DRAFT`/`CANCELLED`/`ARCHIVED`.
  - `GET /ai-tools/v1/activities/search` excludes non-public statuses; `POST /ai-tools/v1/users/names` returns active `users.name` only.
  - `POST /ai-tools/v1/groups/{id}/notify-leaders` deduplicates per `(group_id, idempotency_key)` in PostgreSQL without calling `webpushr_service`.
- **Assistant enablement, join-floor capture, viewer statuses & 9 M2 proxy routes (`tests/test_ai/test_assistant_and_proxy_api.py` — 5/5):**
  - President-or-activity-creator authorization enforced before revealing activity existence/status; non-president creators are blocked (`403`) from org-wide (`activity_ids=[]`) assistant enablement; cross-org linking returns `409`; linked `DRAFT` activities are hidden from non-manager members in `GET /groups/{cid}` and from non-owners in `GET /activities/{id}/groups`.
  - `AI_ENGINE_ENABLED=False` fails closed (`503`) on `enable_assistant` and `create_group(enable_assistant=True)` while plain casual groups still succeed (`201`).
  - Messaging `503` and AI Engine `409` failures during `enable_assistant` cleanly roll back partial `org_id`/`agent_sub`/`assistant_enabled` state and remove the Messaging agent member.
  - Existing-group `enable_assistant` captures Messaging's current `last_seq` into `assistant_joined_seq` and preserves both `assistant_joined_seq` and latest `assistant_last_mode` across lazy sync and `404 group_not_found` self-heal without breaking `create_group` `client_key` idempotency.
  - AI Engine outage isolation during group creation (`201`, `assistant_synced=False`) and deletion (`204`); empty-group GC cleans up both Messaging and AI Engine when only the agent remains.
  - Private `GET /api/messaging/groups/{cid}/viewer-statuses` (`Cache-Control: no-store`) verified across all 5 states (`checked-in`, `check-in-open`, `registered`, `waitlist`, `not-registered`), `TEAM`, `WALK_IN`, multi-window check-in priority (open unchecked window takes precedence over prior check-in), and canonical priority waitlist ordering (`allocation_rank`), strictly isolated per viewer.
  - All 9 frozen M2 Leader Panel proxy routes verified for non-member `404`, member `GET settings` (`200`) vs leader-only `403`, `actor_id` JWT binding, `author_sub` anti-spoofing (`422`), foreign-org `activity_id` rejection (`422 invalid_activity_id`), `PATCH` `null` preservation, zero-byte `DELETE`/`dismiss`, verbatim `409` passthrough (`knowledge_inactive`, `conflict_already_closed`), and `401`/`500` → `503 assistant_unavailable`.
- **Real-PostgreSQL concurrency (`tests/test_ai/test_assistant_concurrency.py` — 1/1):**
  - Independent `NullPool` connections + `asyncio.Barrier` verify rival-org concurrent `enable_assistant` resolves strictly `[success, ConflictError]` with only one agent admitted, and deterministic `delete_group` racing `enable_assistant` refreshes cleanup state under `FOR UPDATE` leaving zero orphaned AI groups.
- **AI Engine prompt formatting (`tests/agents/test_prompts.py` — 1/1 + 98 regression tests):**
  - Verified `_format_activity()` explicitly labels team counts in teams for `registration_mode="team"` and formats `registration_mode="walk_in"` without team-size placeholders.

## Remaining omissions & deferred items

- **Deferred:**
  - Push notification delivery on `POST /ai-tools/v1/groups/{id}/notify-leaders` (`webpushr_service` intentionally not invoked until a push provider is chosen).
  - Periodic background sync sweep for outage-deferred groups (`assistant_enabled=True AND assistant_synced_at IS NULL`) — tracked for M3b.
  - `cams-h5` frontend wiring (via [frontend-leader-panel-guide.md](../../guides/frontend-leader-panel-guide.md) and [frontend-m3-group-assistant-guide.md](../../guides/frontend-m3-group-assistant-guide.md)) and live 4-repo Docker Compose E2E (`M3b`).
