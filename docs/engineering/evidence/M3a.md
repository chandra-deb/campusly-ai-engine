# M3a local verification • 22 December 2026

Backend-only real `Campusly-Core` integration replacing `demo-core` and `DevMessagingTokenMinter`, with zero schema or source changes in `campusly-ai-engine`.

- **`Campusly-Core`:** branch `m3/core-ai-integration` (branched from `grp-core-assistant` `d843b07`), verified commit **`e906cf6`** (`e906cf66dd622b6347da288596b63e2759fa2e73`; 2 commits: `c5c2620` + `e906cf6`).
- **`campusly-ai-engine`:** zero code/migration delta above owner-accepted `m2-verified` (`d3b3e4c` / `a7f4814`); docs/contracts/guide/evidence added on `m3a/core-backend-docs`.
- **Environment:** Linux x86_64; `Campusly-Core` `.venv` Python 3.14.11 (`pytest 9.0.1`), `campusly-ai-engine` `.venv` Python 3.13.18 (`pytest 9.2.0`, `ruff`, `pyright`), real PostgreSQL 15 (`127.0.0.1:55432` via `TEST_POSTGRES_ADMIN_URL`).

| Command | Scope and observed outcome |
| --- | --- |
| `Campusly-Core`: `uv run python -m app.migrations graph` | Exit `0`. `Migration graph valid: 21 revisions, head d4f8a1c3e209`. [Exact output](core-pytest-e906cf6.txt). |
| `Campusly-Core`: `TEST_POSTGRES_ADMIN_URL=... uv run pytest tests/test_ai/ tests/test_messaging/ tests/test_migration_safety.py tests/test_migration_history.py tests/test_acting_president.py tests/test_deployment_migrations.py -v` | Exit `0`. **58 passed, 0 failed** against disposable real PostgreSQL 15 databases migrated through `d4f8a1c3e209` (`12/12` new AI integration tests, `15/15` messaging & concurrency tests, `19/19` migration safety/history tests, `12/12` acting president & deployment migration tests). [Exact output](core-pytest-e906cf6.txt). |
| Cross-repo inter-process contract conformance (`Campusly-Core` FastAPI on loopback TCP + `campusly-ai-engine` real `CoreClient` `extra="forbid"`, `sign_ai_token`, `AgentTokenCache`, `verify_core_token`) | Exit `0`. `CROSS_REPO_CONTRACT_CONFORMANCE=PASS (all 6 /ai-tools/v1/* + bidirectional Ed25519 JWTs)`. [Exact output](conformance-e906cf6.txt). |
| `campusly-ai-engine`: `uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q` | Exit `0`. `0 errors, 0 warnings, 0 informations`; **98 passed, 1 skipped** (opt-in live LLM smoke test) in **22.32s**. |

## What was TESTED and OBSERVED

- **Dual Ed25519 auth & fail-closed config (`tests/test_ai/test_ai_tokens_and_config.py` — 6/6):**
  - `app.ai.keyring` generates `0600` PKCS#8 private PEM and `0644` SPKI `<kid>.pem`.
  - `MessagingTokenMinter.mint_agent_token()` mints valid `messaging+jwt` `kind="agent"` tokens (`events:consume history send members:read`, `TTL <= 600s`) while forbidding `events:consume` on BOTH human and service tokens.
  - `CoreToAITokenMinter` and `AIToCoreTokenVerifier` enforce `EdDSA`, known `kid`, exact `iss`/`aud`, strict int `iat`/`exp`, `±5s` skew, and `<= 300s` inbound / `<= 600s` outbound lifetimes; invalid keys/configs fail closed with zero secret echo; all `/ai-tools/v1/*` routes return `503` when `AI_ENGINE_ENABLED=False`.
- **Root-mounted `/ai-tools/v1/*` & C5 privacy allowlist (`tests/test_ai/test_ai_tools_api.py` — 3/3):**
  - Full auth/scope matrix (`401 unauthorized`, `403 forbidden`, case-insensitive `Bearer` header, `message` included).
  - `POST /ai-tools/v1/agents/{sub}/credential` (`Cache-Control: no-store`, active orgs only, `404` for inactive/malformed).
  - `GET /ai-tools/v1/groups/{id}` returns live Messaging human managers + linked `PUBLISHED/ACTIVE/COMPLETED` activities only (excludes drafts and casual groups).
  - `GET /ai-tools/v1/activities/{id}/public` enforces exact 16-key allowlist (zero `reviewer_emails`, `questionnaire_schema`, or student records), maps `INDIVIDUAL`/`TEAM`/`WALK_IN` capacities accurately, excludes cancelled sessions, and returns `404` for `DRAFT`/`CANCELLED`/`ARCHIVED`.
  - `GET /ai-tools/v1/activities/search` excludes non-public statuses; `POST /ai-tools/v1/users/names` returns active `users.name` only.
  - `POST /ai-tools/v1/groups/{id}/notify-leaders` deduplicates per `(group_id, idempotency_key)` in PostgreSQL without calling `webpushr_service`.
- **Assistant enablement, linked activities, viewer statuses & 9 M2 proxy routes (`tests/test_ai/test_assistant_and_proxy_api.py` — 3/3):**
  - Simple president-or-activity-creator authorization enforced before revealing activity existence/status; cross-org linking returns `409`; linked `DRAFT` activities are hidden from non-manager members in `GET /groups/{cid}` and from non-owners in `GET /activities/{id}/groups`.
  - AI Engine outage isolation during group creation (`201`, `assistant_synced=False`) and deletion (`204`); lazy registration preserves chosen `assistant_initial_mode` (`mention_only`); `404 group_not_found` from AI Engine self-heals automatically; empty-group GC cleans up both Messaging and AI Engine when only the agent remains.
  - Private `GET /api/messaging/groups/{cid}/viewer-statuses` (`Cache-Control: no-store`) verified across all 5 states (`checked-in`, `check-in-open`, `registered`, `waitlist`, `not-registered`), `TEAM`, and `WALK_IN`, strictly isolated per viewer.
  - All 9 frozen M2 Leader Panel proxy routes verified for non-member `404`, member `GET settings` (`200`) vs leader-only `403`, `actor_id` JWT binding, `author_sub` anti-spoofing (`422`), `PATCH` `null` preservation, zero-byte `DELETE`/`dismiss`, verbatim `409` passthrough (`knowledge_inactive`, `conflict_already_closed`), and `401`/`500` → `503 assistant_unavailable`.
- **Cross-family security & concurrency review (`claude-sonnet-5-5`):**
  - Audited full `Campusly-Core` diff; surfaced and fixed P1 draft-activity leak to non-managers, P1 `list_activity_groups` title leak, P1 lazy-sync mode clobbering, P1 orphan AI groups on terminal delete/GC/race paths, P2 concurrent `enable_assistant` rogue-agent race, P2 per-group notification PK, P2 auth-order activity probing, P2 `404 group_not_found` self-heal, and `events:consume` restriction on service tokens.

## Remaining omissions & status

- **Deferred by owner direction (22 December 2026):**
  - Push notification delivery on `POST /ai-tools/v1/groups/{id}/notify-leaders` (`webpushr_service` intentionally not invoked until a push provider is chosen).
  - `cams-h5` frontend implementation (delegated to teammate via [frontend-leader-panel-guide.md](../../guides/frontend-leader-panel-guide.md) and [frontend-m3-group-assistant-guide.md](../../guides/frontend-m3-group-assistant-guide.md)).
  - Full 4-repo live Docker Compose E2E (`M3b`, once `cams-h5` frontend lands).
- **OWNER ACCEPTANCE REQUIRED:** Local backend verification is separate from owner acceptance, merging `Campusly-Core` `m3/core-ai-integration` into `grp-core-assistant`, and remote publication.
