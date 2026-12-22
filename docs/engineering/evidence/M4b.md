# M4b local verification • 22–23 December 2026

`cams-h5` DM `Draft reply` + post-send save-to-knowledge wiring, production container smoke for `campusly-ai-engine` `compose.prod.yaml`, and full live 4-repository E2E.

- **`cams-h5`:** branch `m4/frontend-draft-reply` (from `grp-h5-assistant` `ad60ce1`), verified commit **`7e08fc4`** (`7e08fc47a168a10b0ce6183a64ec745ca1a8850c`). Modified:
  `api.constants.ts`, `chat.api.ts`, `chat.repository.api.ts`, `chat.mock.ts`, `chat.models.ts`, `chat.types.ts`, `room.vue`, and `api.repository.test.mjs`.
- **`CAMS` (`Campusly-Core`):** baseline `grp-core-assistant` **`0a72f360`** (M4a PR #112); local compose worker fix branch `m4b/local-compose-fix` at **`528bbca1`** (`528bbca1dc7eafca6798eab9f6ab1ae74e165ecf`), mounting the messaging signing key for the local `worker` service.
- **`campusly-ai-engine`:** branch `m4b/frontend-prod-e2e` from `grp-ai-engine` **`caed7f9`** (`m4a-verified`); code commits:
  - **`b3bf392`** — clear root-owned `/tmp/uv-cache` before `USER campusly` in `Dockerfile` so `uv run --no-sync` works as uid 10001.
  - **`f2cbd66`** — `scripts/m4b_live_e2e.py` (51-check live 4-repo smoke).
  - Evidence + handoff + guide update in this commit; annotated tags **`m3-verified`** and **`m4-verified`** on the verified baseline.
- **`campusly-messaging`:** untouched `main` at **`f8afdf5`** (`f8-verified`).
- **Environment:** Linux x86_64; Docker Compose v5.0.2; `cams-h5` Node v24.14.1/npm 11.11.0; `campusly-ai-engine` Python 3.13.17, pytest 9.2.0, ruff 0.17.8, pyright 1.1.414; Go 1.25.0 for live F8 410 test; real PostgreSQL 15; headless Chrome 158; live OpenCode Go `deepseek-v4.1-flash`.

| Command / check | Observed outcome |
| --- | --- |
| `cams-h5`: `npm run type-check && npm test && npm run test:push && npm run build:h5` | Exit `0` at `7e08fc4`. **578 passed, 0 failed**; push tests **9 passed**; `uni build` complete. [cams-h5-check-7e08fc4.txt](cams-h5-check-7e08fc4.txt). |
| `campusly-ai-engine`: `make check` & `make verify` at `f2cbd66` | Exit `0`. Ruff check/format clean, strict pyright `0 errors`; **117 passed, 1 skipped** (opt-in live LLM smoke) with real PostgreSQL 15 and live unmodified `campusly-messaging` Schema v6 binary. [check-f2cbd66.txt](check-f2cbd66.txt), [verify-f2cbd66.txt](verify-f2cbd66.txt). |
| `scripts/m4b_live_e2e.py` against live 4-repo stack | Exit `0`, **51 passed, 0 failed**, `M4B_LIVE_4REPO_E2E=PASS`. [live-4repo-e2e-m4b.txt](live-4repo-e2e-m4b.txt). |
| Production container `docker build` + `compose.prod.yaml` smoke | Exit `0`. Non-root uid 10001, no `CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH`, migration `0003_m4_recheck_retention`, `/readyz` ready, `/metrics` counters, CAMS → `ai-api:8095` reachable. [ai-prod-container-m4b.txt](ai-prod-container-m4b.txt). |
| `cams-h5` live browser UI smoke | Passed for Draft reply answer prefill, unanswered note, manual send save prompt, and save-to-knowledge persistence. [cams-h5-browser-e2e-m4b.txt](cams-h5-browser-e2e-m4b.txt). |
| `CAMS` compose worker config (commit `528bbca1`) | `docker compose ... config` includes signing key file/mount for worker; one-off worker config check `worker_config_ok True True`. [cams-worker-compose-m4b.txt](cams-worker-compose-m4b.txt). |

## What was TESTED and OBSERVED

- **`cams-h5` M4 frontend wiring (unit + build):**
  - Added `GET /messaging/assistant/led-groups` and `POST /messaging/assistant/draft-reply` API clients (30s timeout, no network retry) and DTO/domain mapping.
  - `ApiChatRepository.listLedGroups()` maps led groups and degrades `503` → `[]`; `draftReply()` reads the target + up to 10 preceding non-recalled human turns from the room cache, maps `senderId === viewer.id ? leader : student`, caps text, omits `org_id`/`group_id`/`activity_id`, maps all outcomes/save targets, and propagates `403`/`429`/`503`.
  - `room.vue` lifts `isMock` gates for DM leaders discovered via `led-groups`, disables duplicate drafting while in flight, prefills `answer`/`undecided`/`public-only` drafts with removable source banner, shows note banners for `confirming`/`ambiguous`/`unanswered`/`decline`, hides/disables save for `decline`, and offers post-send save-to-knowledge with target picker, editable topic, optional linked `activity_id` chips, and `addKnowledge` call to the existing M2 endpoint. Mock mode remains intact.
- **Production container smoke:** initial `docker build`/migrate failed with `Failed to initialize cache at /tmp/uv-cache: Permission denied` because the build left a root-owned uv cache in `/tmp`; fixed by `rm -rf /tmp/uv-cache` before `USER campusly` (`b3bf392`). Rebuilt image runs API/worker as uid 10001 with prod compose env-file; migration reaches `0003_m4_recheck_retention`; API `/readyz`/`/metrics` work; dev messaging minter env is unset.
- **Live 4-repo E2E (51 checks):** synthetic leader/student registration/login, leader org-1 president grant, assistant-enabled group linked to activity 1, Core → AI lazy registration, led-groups discovery (leader/student/no-store), group detail/linked activity/org, manual knowledge create/list + member/non-member fail-closed, settings PATCH mode reconciliation, invite redeem + student membership/invite privacy, viewer statuses (`no-store`), activity-group discovery, DM creation/send via Messaging human token, real LLM draft reply grounded in saved knowledge (`outcome=answer`, source label, save targets, `no-store`), student `403` fail-closed + `no-store`, and full group `@assistant` loop (student message → F8 worker → Core `/ai-tools/v1/*` → LLM → agent reply with `metadata`).
- **Live browser UI smoke (headless Chrome CDP):** leader logged in through the H5 student-ID login; DM inbox/room showed `Direct message · Leader tools` and `Draft reply`; clicking Draft reply prefilled composer with real LLM answer + `Draft from ... · edit before sending`; after a new student message, clicking Draft reply showed the `unanswered` note banner with empty composer; typing/sending a manual answer displayed `Save this answer to a group’s knowledge?`; opening the sheet and saving persisted a `source_kind=manual` knowledge item linked to activity 1, verified via Core API.
- **CAMS local worker fix:** base `docker-compose.messaging.yml` applied messaging env/key mount only to `backend`, leaving `worker` failing settings validation when `MESSAGING_ENABLED=true`; added the same env/mount to `worker` in `528bbca1` and validated with compose config + one-off container check.

## Remaining omissions & deferred items

- **Not pushed/merged:** local branches `cams-h5` `m4/frontend-draft-reply` (`7e08fc4`), `CAMS` `m4b/local-compose-fix` (`528bbca1`), and `campusly-ai-engine` `m4b/frontend-prod-e2e` (tags `m3-verified`, `m4-verified`) await owner review, push, PR and merge.
- **Push notifications (`notify-leaders`):** still deferred until a push provider is chosen.
- **Activity edits during AI Engine outage:** best-effort 2s non-blocking Core recheck hook; durable outbox remains a documented limitation from M4a.
- **Live browser CDP driver:** temporary local script (raw output archived); not committed as a maintained test harness. Production deployment/publishing was not performed.
