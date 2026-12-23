# M4b local verification • 22–23 December 2026

`cams-h5` DM `Draft reply` + post-send save-to-knowledge wiring, production container smoke for `campusly-ai-engine` `compose.prod.yaml`, and full live 4-repository E2E. Updated after PR review fixes on Frontend #78 and AI Engine #3.

- **`cams-h5`:** branch `m4/frontend-draft-reply` (from `grp-h5-assistant` `ad60ce1`), PR #78 head **`c6d2a0c`** (`c6d2a0cc0713a4deda7f2a0b16775ae9b0d25006`):
  - `7e08fc4`: wire `GET /messaging/assistant/led-groups` + `POST /messaging/assistant/draft-reply`; repository request shaping/outcome mapping; DM leader discovery, note/source banners, post-send save-to-knowledge; tests.
  - `9548001`: fix save-to-knowledge topic input height.
  - `629d483`: add compressed live H5 screenshots under `docs/screenshots/m4b-live/`.
  - `c6d2a0c`: review fixes — monotonic `draftRequestSeq` invalidation of in-flight draft requests on send, reply selection, recall, discard, cleanup, and room changes; composer disabled while drafting; stale responses/errors ignored; mock `General` selection forwards explicit `activityId: null` and live `addKnowledge` omits null; transient `led-groups` failures retry on later `onShow`.
- **`CAMS` (`Campusly-Core`):** baseline `grp-core-assistant` **`0a72f360`** (M4a PR #112); local compose worker fix PR #113 head **`528bbca1`** (`528bbca1dc7eafca6798eab9f6ab1ae74e165ecf`), mounting the messaging signing key for the local `worker` service.
- **`campusly-ai-engine`:** branch `m4b/frontend-prod-e2e` from `grp-ai-engine` **`caed7f9`** (`m4a-verified`), PR #3:
  - **`b3bf392`** — clear root-owned `/tmp/uv-cache` before `USER campusly` in `Dockerfile` so `uv run --no-sync` works as uid 10001.
  - **`f2cbd66`** — `scripts/m4b_live_e2e.py` (51-check live 4-repo smoke).
  - **`ba8d6b6`** — review fix: script provisions its own isolated organization + `PUBLISHED` activity fixture (no dependency on pre-existing org/activity IDs), honors `CAMS_DB_CONTAINER` / `CAMS_API_BASE_URL`, and guide documents the fresh-DB fixture SQL.
  - Evidence/handoff/guide updates in this commit.
- **`campusly-messaging`:** untouched `main` at **`f8afdf5`** (`f8-verified`).
- **Environment:** Linux x86_64; Docker Compose v5.0.2; `cams-h5` Node v24.14.1/npm 11.11.0; `campusly-ai-engine` Python 3.13.17, pytest 9.2.0, ruff 0.17.8, pyright 1.1.414; Go 1.25.0 for live F8 410 test; real PostgreSQL 15; headless Chrome 158; live OpenCode Go `deepseek-v4.1-flash`.

| Command / check | Observed outcome |
| --- | --- |
| `cams-h5`: `npm run type-check && npm test && npm run test:push && npm run build:h5` | Exit `0` at final PR head `c6d2a0c`. **585 passed, 0 failed** (includes new room draft race/retry/General-save tests); push tests **9 passed**; `uni build` complete. [cams-h5-check-c6d2a0c.txt](cams-h5-check-c6d2a0c.txt); initial run at `7e08fc4` in [cams-h5-check-7e08fc4.txt](cams-h5-check-7e08fc4.txt). |
| `campusly-ai-engine`: `make check` & `make verify` at `ba8d6b6` | Exit `0`. Ruff check/format clean, strict pyright `0 errors`; **117 passed, 1 skipped** (opt-in live LLM smoke) with real PostgreSQL 15 and live unmodified `campusly-messaging` Schema v6 binary. [check-ba8d6b6.txt](check-ba8d6b6.txt), [verify-ba8d6b6.txt](verify-ba8d6b6.txt); initial run at `f2cbd66` in [check-f2cbd66.txt](check-f2cbd66.txt)/[verify-f2cbd66.txt](verify-f2cbd66.txt). |
| `scripts/m4b_live_e2e.py` against live 4-repo stack | Exit `0`, **51 passed, 0 failed**, `M4B_LIVE_4REPO_E2E=PASS`; run created its own fixture (`org=4`, `activity=3`) on the existing DB to prove no hardcoded org/activity dependency. [live-4repo-e2e-m4b.txt](live-4repo-e2e-m4b.txt). |
| Production container `docker build` + `compose.prod.yaml` smoke | Exit `0`. Non-root uid 10001, no `CAMPUSLY_AI_DEV_MESSAGING_SIGNING_KEY_PATH`, migration `0003_m4_recheck_retention`, `/readyz` ready, `/metrics` counters, CAMS → `ai-api:8095` reachable. [ai-prod-container-m4b.txt](ai-prod-container-m4b.txt). |
| `cams-h5` live browser UI smoke (at `629d483`) | Passed for Draft reply answer prefill, unanswered note, manual send save prompt, and save-to-knowledge persistence; compressed screenshots committed in `cams-h5` `docs/screenshots/m4b-live/`. [cams-h5-browser-e2e-m4b.txt](cams-h5-browser-e2e-m4b.txt). |
| `CAMS` compose worker config (commit `528bbca1`) | `docker compose ... config` includes signing key file/mount for worker; one-off worker config check `worker_config_ok True True`. [cams-worker-compose-m4b.txt](cams-worker-compose-m4b.txt). |

## What was TESTED and OBSERVED

- **`cams-h5` M4 frontend wiring + review fixes:**
  - Added `GET /messaging/assistant/led-groups` and `POST /messaging/assistant/draft-reply` API clients (30s timeout, no network retry) and DTO/domain mapping; `listLedGroups()` maps led groups and degrades `503` → `[]`; `draftReply()` reads the target + up to 10 preceding non-recalled human turns from room cache, maps roles/outcomes/save targets, omits org/group IDs, and propagates errors.
  - `room.vue` shows Draft reply for live DM leaders discovered via `led-groups`, prefills `answer`/`undecided`/`public-only` with removable source banner, shows note banners for `confirming`/`ambiguous`/`unanswered`/`decline`, and offers post-send save-to-knowledge with target/topic/optional activity.
  - **Review fixes verified (`c6d2a0c`):** added 6 component tests in `room-draft.test.mjs` proving stale draft responses/errors are ignored after sending, selecting Reply, switching rooms, and target recall; composer disabled while drafting; transient `led-groups` failure retries on `onShow`; save-to-knowledge forwards explicit `null` for General; repository/mock tests verify live omits `activity_id` and mock does not fall back to first activity.
  - Screenshots in `cams-h5/docs/screenshots/m4b-live/` captured live with realistic synthetic data (Grace Lin / Daniel Wu, Campus Tech Meetup 2026), downscaled to 430px wide/192 colors.
- **Production container smoke:** initial image failed at migrate with `Failed to initialize cache at /tmp/uv-cache: Permission denied`; fixed by removing root-owned `/tmp/uv-cache` before `USER campusly` (`b3bf392`). Rebuilt image runs API/worker as uid 10001 with `compose.prod.yaml`; migration reaches `0003_m4_recheck_retention`; `/readyz`/`/metrics` work; dev messaging minter env is unset.
- **Live 4-repo E2E (51 checks):** synthetic registration/login, script-provisioned org/activity fixture + PRESIDENT role, assistant group sync, led-groups discovery (leader/student/no-store), linked activity/org detail, manual knowledge, fail-closed member/non-member gates, settings PATCH mode reconciliation, invite/membership, viewer statuses, activity-group discovery, DM create/send, real LLM draft reply grounded in saved knowledge, non-leader `403` + `no-store`, and full group `@assistant` F8 worker loop with agent reply metadata.
- **Live browser UI smoke (headless Chrome CDP):** verified leader login, inbox, DM room Draft reply chip, real LLM answer prefill + source banner, unanswered note banner, manual send save prompt, save sheet, toast, and persisted manual knowledge; raw log archived.

## Remaining omissions & deferred items

- **PRs open awaiting review/merge:** Frontend #78 (`c6d2a0c`), Core #113 (`528bbca1`), AI Engine #3 (`ba8d6b6` + evidence commit). Local annotated tags `m3-verified` / `m4-verified` remain on `3a1a87d` (pre-review-fix baseline); follow-up verification commits are on the PR branches.
- **Push notifications (`notify-leaders`):** deferred until a provider is chosen.
- **Activity edits during AI Engine outage:** best-effort 2s non-blocking Core recheck hook; durable outbox remains a documented limitation from M4a.
- **Production deploy/publish:** not performed; only local Docker Compose production-container smoke.
