# M4b handoff • DM Draft Reply Frontend, Production Container Smoke & Live 4-Repo E2E

Scope: `cams-h5` implementation of the [M4 frontend guide](../guides/frontend-m4-draft-reply-guide.md), production container smoke (`Dockerfile` + `compose.prod.yaml`), and full live 4-repository E2E. Push notifications remain deferred until a provider is chosen.

**IMPLEMENTED, TESTED, and VERIFIED locally; PRs open pending review/merge.**

## Git orientation across repositories

- **`cams-h5`:** branch **`m4/frontend-draft-reply`** (from `grp-h5-assistant` `ad60ce1`), PR #78 head **`c6d2a0c`** (`c6d2a0cc0713a4deda7f2a0b16775ae9b0d25006`):
  - `7e08fc4`: wire `GET /messaging/assistant/led-groups` + `POST /messaging/assistant/draft-reply` (30s timeout, no network retry); repository request shaping (cached history, role mapping, recalled filtering, 10-turn cap, no `org_id`/`group_id`/`activity_id`); all outcome handling/note banners; leader discovery; post-send save-to-knowledge; unit tests.
  - `9548001`: fix save-to-knowledge topic input height.
  - `629d483`: add compressed live H5 screenshots under `docs/screenshots/m4b-live/`.
  - `c6d2a0c`: review fixes — `draftRequestSeq` invalidation of in-flight draft responses/errors on send/reply/recall/discard/cleanup/room change, composer disabled while drafting, mock General `activityId: null` parity, transient `led-groups` retry, and 6 new room component tests.
- **`CAMS` (`Campusly-Core`):** branch **`m4b/local-compose-fix`** (from `grp-core-assistant` `0a72f360`), PR #113 head **`528bbca1`**: mount messaging signing key/env on local `worker` service in `docker-compose.messaging.yml`.
- **`campusly-ai-engine`:** branch **`m4b/frontend-prod-e2e`** (from `grp-ai-engine` `caed7f9`, `m4a-verified`), PR #3:
  - `b3bf392`: clear root-owned `/tmp/uv-cache` in `Dockerfile` before `USER campusly`.
  - `f2cbd66`: add `scripts/m4b_live_e2e.py`.
  - `ba8d6b6`: review fix — script provisions its own org + PUBLISHED activity fixture (fresh-DB safe), honors `CAMS_DB_CONTAINER`/`CAMS_API_BASE_URL`; guide adds fresh-DB fixture SQL.
  - Docs/evidence commit: updated [local-full-stack-setup.md](../guides/local-full-stack-setup.md), [roadmap.md](../engineering/roadmap.md), [M3b evidence](../engineering/evidence/M3b.md)/[handoff](M3b.md), [M4b evidence](../engineering/evidence/M4b.md), and raw evidence outputs.
- **`campusly-messaging`:** untouched `main` `f8afdf5` (`f8-verified`).

## Reproduce

1. **`cams-h5` verification at `c6d2a0c`:**
   ```bash
   cd <cams-h5>
   npm run type-check && npm test && npm run test:push && npm run build:h5
   ```
   Observed: type-check clean, **585 passed**, push **9 passed**, build complete ([cams-h5-check-c6d2a0c.txt](../engineering/evidence/cams-h5-check-c6d2a0c.txt)).
2. **`campusly-ai-engine` checks at `ba8d6b6`:**
   ```bash
   cd <campusly-ai-engine>
   UV_PROJECT_ENVIRONMENT=<main-repo>/.venv \
   COMPOSE_PROJECT_NAME=campusly-ai-engine \
   CAMPUSLY_MESSAGING_REPO=<workspace>/campusly-messaging \
   PATH="<go-1.25-bin>:$PATH" make check && make verify
   ```
   Observed: ruff/format clean, strict pyright `0 errors`, **117 passed, 1 skipped** ([check-ba8d6b6.txt](../engineering/evidence/check-ba8d6b6.txt), [verify-ba8d6b6.txt](../engineering/evidence/verify-ba8d6b6.txt)).
3. **Production container smoke:** per guide Section 7, `docker build -t campusly-ai-engine:m4b .` and `compose.prod.yaml` with local CAMS override; observed uid 10001, no dev minter env, migration `0003_m4_recheck_retention`, `/readyz` 200, `/metrics` present, CAMS → `ai-api:8095` reachable ([ai-prod-container-m4b.txt](../engineering/evidence/ai-prod-container-m4b.txt)).
4. **Live 4-repo E2E:** per guide Sections 5–9; observed **51 passed, 0 failed**, `M4B_LIVE_4REPO_E2E=PASS`, with script-provisioned fixture `org=4`/`activity=3` ([live-4repo-e2e-m4b.txt](../engineering/evidence/live-4repo-e2e-m4b.txt)).
5. **Live H5 browser smoke + screenshots (captured at `629d483`):** [cams-h5-browser-e2e-m4b.txt](../engineering/evidence/cams-h5-browser-e2e-m4b.txt); compressed screenshots in `cams-h5` `docs/screenshots/m4b-live/`.

## Remaining risks & deferred items

- **PRs open:** Frontend #78, Core #113, AI Engine #3 awaiting review/merge; local tags `m3-verified` / `m4-verified` remain at `3a1a87d`.
- **Push notification delivery (`notify-leaders`):** deferred until a push provider is chosen.
- **Durable Core outbox for activity edits during AI Engine outage:** documented M4a limitation (best-effort 2s non-blocking recheck).
- **Production deploy/publish:** not performed; only local Docker Compose production-container smoke.
