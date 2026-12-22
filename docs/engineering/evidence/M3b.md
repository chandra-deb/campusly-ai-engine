# M3b local verification • 22–23 December 2026

`cams-h5` M2/M3 frontend wiring plus live 4-repository E2E (`campusly-messaging` + `CAMS` + `campusly-ai-engine` production compose + `cams-h5`), retiring `demo-core` and `DevMessagingTokenMinter` from the live path.

- **`cams-h5`:** `grp-h5-assistant` at **`ad60ce1`** (merge of PR #77 `feat/m3-assistant-wiring`, M2 Leader Panel + M3 assistant/linked activities/viewer statuses); final live E2E also exercised the M4b branch `m4/frontend-draft-reply` at **`7e08fc4`**.
- **`CAMS`:** `grp-core-assistant` at **`0a72f360`** (PR #112, M4a backend) plus local compose worker fix **`528bbca1`** (`m4b/local-compose-fix`).
- **`campusly-messaging`:** `main` at **`f8afdf5`** (`f8-verified`).
- **`campusly-ai-engine`:** `m4b/frontend-prod-e2e` based on `grp-ai-engine` **`caed7f9`** (`m4a-verified`); production image built with Dockerfile fix **`b3bf392`** and E2E script **`f2cbd66`**.
- **Environment:** Linux x86_64; Docker Compose v5.0.2; `campusly-messaging` local stack ports 28094–28097; `CAMS` container port 8000; `campusly-ai-engine` prod compose (`m4b-e2e-ai`) API 8095 with PostgreSQL 15; `cams-h5` Vite dev server 5173; headless Google Chrome 158.0.8127.88 for UI smoke; OpenCode Go `deepseek-v4.1-flash` live LLM.

| Command / check | Scope and observed outcome |
| --- | --- |
| `cams-h5`: `npm run type-check`, `npm test`, `npm run test:push`, `npm run build:h5` | Exit `0` at `7e08fc4`. `vue-tsc --noEmit` clean; **578 passed, 0 failed**; push tests **9 passed**; `uni build` complete. [Exact output](cams-h5-check-7e08fc4.txt). |
| `campusly-ai-engine`: `make check` & `make verify` at `f2cbd66` | Exit `0`. Ruff check/format clean; strict pyright `0 errors`; **117 passed, 1 skipped** (opt-in live LLM smoke) against real PostgreSQL 15 + live unmodified `campusly-messaging` Schema v6 binary. [check-f2cbd66.txt](check-f2cbd66.txt), [verify-f2cbd66.txt](verify-f2cbd66.txt). |
| Live 4-repo E2E (`scripts/m4b_live_e2e.py`) | Exit `0`. **51 passed, 0 failed**, `M4B_LIVE_4REPO_E2E=PASS`. [live-4repo-e2e-m4b.txt](live-4repo-e2e-m4b.txt). |
| `cams-h5` live browser smoke (headless Chrome via CDP) | Passed: leader login, live DM inbox/room shows `Direct message · Leader tools` + `Draft reply`; real Draft reply prefill + source banner; `unanswered` note banner with empty composer; manual send shows save prompt; Save to knowledge sheet persists manual knowledge (`source_kind=manual`, `activity_id=1`). [cams-h5-browser-e2e-m4b.txt](cams-h5-browser-e2e-m4b.txt). |
| Production container smoke (`compose.prod.yaml`) | Passed: non-root `uid=10001(campusly)`, `CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH` unset, Alembic head `0003_m4_recheck_retention`, `/readyz` 200 `ready`, `/metrics` Prometheus counters, and CAMS container reachability to `http://ai-api:8095`. [ai-prod-container-m4b.txt](ai-prod-container-m4b.txt). |

## What was TESTED and OBSERVED

- **Real Core ↔ Messaging integration:** synthetic leader/student registered via `/api/auth/register`; leader created an assistant-enabled group linked to existing `PUBLISHED` activity 1 (`assistant_enabled=true`, `assistant_synced=true`, `agent_sub=org-1-assistant`); student redeemed invite; `GET /api/messaging/groups/{cid}` returned linked activity + org; student could not see active invite; activity membership-filtered `GET /api/messaging/activities/1/groups` included the joined group; `GET /api/messaging/groups/{cid}/viewer-statuses` returned statuses with `Cache-Control: no-store`.
- **Leader Panel / M3 settings proxy:** `GET /assistant/settings` 200, `PATCH mode=mention_only` then `mode=auto` both 200, `GET /assistant/escalations` 200; non-leader member knowledge list `403` and non-member `404`; unauthenticated/unauthorized paths fail closed.
- **M3b real assistant loop (all 4 repos):** student sent `@assistant` question in the enabled group; `campusly-ai-engine` prod worker consumed the F8 event via Messaging, called Core `/ai-tools/v1/*` with Core-issued agent credential, called live LLM, and posted an `agent:org-1-assistant` reply with valid Schema v6 `message.metadata` (`outcome=answer`, grounded source).
- **M4b DM Draft reply + knowledge loop:** student sent DM via Core-minted human token to Messaging; leader `GET /api/messaging/assistant/led-groups` returned the assistant-enabled group with `Cache-Control: no-store`; student got `groups: []`; leader `POST /api/messaging/assistant/draft-reply` returned grounded `answer` (~3–4s) with source label + save targets; student got `403 {"error":"not_a_group_leader"}` with `no-store`; manual knowledge save via `POST .../assistant/knowledge` persisted manual answer; browser UI exercised prefill, unanswered note, manual send save prompt, and save sheet.

## Remaining omissions & deferred items

- Owner review, push/PR/merge for local branches (`cams-h5` `m4/frontend-draft-reply`, `CAMS` `m4b/local-compose-fix`, `campusly-ai-engine` `m4b/frontend-prod-e2e`) pending explicit authorization.
- Push notification provider delivery (`notify-leaders`) remains deferred until a provider is chosen.
- Real production deployment/rollout is not performed; only local Docker Compose production-container smoke.
- Browser smoke was scripted via headless Chrome CDP; the CDP driver itself is a temporary harness, while raw output is archived here.
