# M3b local verification • 22–23 December 2026

`cams-h5` M2/M3 frontend wiring plus live 4-repository E2E (`campusly-messaging` + `CAMS` + `campusly-ai-engine` production compose + `cams-h5`), retiring `demo-core` and `DevMessagingTokenMinter` from the live path. Updated after PR review fixes.

- **`cams-h5`:** `grp-h5-assistant` at **`ad60ce1`** (merge of PR #77 `feat/m3-assistant-wiring`, M2 Leader Panel + M3 assistant/linked activities/viewer statuses); final live E2E ran on M4b branch `m4/frontend-draft-reply` PR #78 head **`c6d2a0c`** (initial live browser captures at `629d483`).
- **`CAMS`:** `grp-core-assistant` at **`0a72f360`** (PR #112, M4a backend) plus local compose worker fix **`528bbca1`** (PR #113, `m4b/local-compose-fix`).
- **`campusly-messaging`:** `main` at **`f8afdf5`** (`f8-verified`).
- **`campusly-ai-engine`:** `m4b/frontend-prod-e2e` based on `grp-ai-engine` **`caed7f9`** (`m4a-verified`); production image built with Dockerfile fix **`b3bf392`**, E2E script **`f2cbd66`**, and review fixture fix **`ba8d6b6`**.
- **Environment:** Linux x86_64; Docker Compose v5.0.2; `campusly-messaging` local stack ports 28094–28097; `CAMS` container port 8000; `campusly-ai-engine` prod compose (`m4b-e2e-ai`) API 8095 with PostgreSQL 15; `cams-h5` Vite dev server 5173; headless Google Chrome 158.0.8127.88 for UI smoke; OpenCode Go `deepseek-v4.1-flash` live LLM.

| Command / check | Scope and observed outcome |
| --- | --- |
| `cams-h5`: `npm run type-check`, `npm test`, `npm run test:push`, `npm run build:h5` | Exit `0` at final PR head `c6d2a0c`. `vue-tsc --noEmit` clean; **585 passed, 0 failed**; push tests **9 passed**; `uni build` complete. [cams-h5-check-c6d2a0c.txt](cams-h5-check-c6d2a0c.txt); initial run at `7e08fc4` in [cams-h5-check-7e08fc4.txt](cams-h5-check-7e08fc4.txt). |
| `campusly-ai-engine`: `make check` & `make verify` at `ba8d6b6` | Exit `0`. Ruff check/format clean; strict pyright `0 errors`; **117 passed, 1 skipped** (opt-in live LLM smoke) against real PostgreSQL 15 + live unmodified `campusly-messaging` Schema v6 binary. [check-ba8d6b6.txt](check-ba8d6b6.txt), [verify-ba8d6b6.txt](verify-ba8d6b6.txt); earlier run at `f2cbd66` in [check-f2cbd66.txt](check-f2cbd66.txt), [verify-f2cbd66.txt](verify-f2cbd66.txt). |
| Live 4-repo E2E (`scripts/m4b_live_e2e.py`) | Exit `0`. **51 passed, 0 failed**, `M4B_LIVE_4REPO_E2E=PASS`; script now provisions its own org/activity fixture (`org=4`, `activity=3` in this run) and accepts `CAMS_DB_CONTAINER`/`CAMS_API_BASE_URL`. [live-4repo-e2e-m4b.txt](live-4repo-e2e-m4b.txt). |
| `cams-h5` live browser smoke (headless Chrome via CDP, at `629d483`) | Passed: leader login, live DM inbox/room shows `Direct message · Leader tools` + `Draft reply`; real Draft reply prefill + source banner; `unanswered` note banner with empty composer; manual send shows save prompt; Save to knowledge sheet persists manual knowledge. [cams-h5-browser-e2e-m4b.txt](cams-h5-browser-e2e-m4b.txt). |
| Production container smoke (`compose.prod.yaml`) | Passed: non-root `uid=10001(campusly)`, `CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH` unset, Alembic head `0003_m4_recheck_retention`, `/readyz` 200 `ready`, `/metrics` Prometheus counters, and CAMS container reachability to `http://ai-api:8095`. [ai-prod-container-m4b.txt](ai-prod-container-m4b.txt). |

## What was TESTED and OBSERVED

- **Real Core ↔ Messaging integration:** synthetic leader/student registration, script-provisioned org + PUBLISHED activity + PRESIDENT role on fresh-DB-safe fixture, assistant-enabled group linked to fixture activity (`assistant_enabled=true`, `assistant_synced=true`, `agent_sub=org-4-assistant`), invite redeem, group detail linked activity/org, member-only activity groups, private viewer statuses with `no-store`, and fail-closed non-leader/non-member knowledge access.
- **Leader Panel / M3 settings proxy:** settings GET/PATCH (`mention_only` → `auto`) and escalations list succeed; unauthorized knowledge reads return `403`/`404`.
- **M3b real assistant loop (all 4 repos):** student `@assistant` question in enabled group; AI Engine prod worker consumed F8 event via Messaging, called Core `/ai-tools/v1/*` with Core-issued agent credential, called live LLM, and posted `agent:<org>-assistant` reply with valid Schema v6 `message.metadata` (`outcome=answer`, grounded source).
- **M4b DM Draft reply + knowledge loop:** leader led-groups discovery (`no-store`), student empty groups, grounded real-LLM draft reply (source label + save targets), student `403 not_a_group_leader` with `no-store`, manual knowledge save, and browser UI smoke verified prefill, unanswered note, save prompt, save sheet, toast, and persisted manual knowledge.

## Remaining omissions & deferred items

- PRs open awaiting review/merge: Frontend #78 (`c6d2a0c`), Core #113 (`528bbca1`), AI Engine #3 (`ba8d6b6` + evidence commit). Local tags `m3-verified` / `m4-verified` remain at `3a1a87d`.
- Push notification provider delivery (`notify-leaders`) remains deferred until a provider is chosen.
- Production deployment/rollout is not performed; only local Docker Compose production-container smoke.
- Browser smoke was scripted via headless Chrome CDP; the CDP driver was a temporary harness, while raw output and screenshots are archived in the repos.
