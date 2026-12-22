# M4b handoff • DM Draft Reply Frontend, Production Container Smoke & Live 4-Repo E2E

Scope: `cams-h5` implementation of the [M4 frontend guide](../guides/frontend-m4-draft-reply-guide.md), production container smoke (`Dockerfile` + `compose.prod.yaml`), and full live 4-repository E2E. Push notifications remain deferred until a provider is chosen.

**IMPLEMENTED, TESTED, and VERIFIED locally.** Pending owner review, push/PR/merge.

## Git orientation across repositories

- **`cams-h5`:** branch **`m4/frontend-draft-reply`** (from `grp-h5-assistant` `ad60ce1`), verified commit **`7e08fc4`**:
  - `7e08fc4`: wire `GET /messaging/assistant/led-groups` + `POST /messaging/assistant/draft-reply` (30s timeout, no network retry); repository request shaping (cached history, role mapping, recalled filtering, 10-turn cap, no `org_id`/`group_id`/`activity_id`); all outcome handling and note banners; leader discovery in DM rooms; post-send save-to-knowledge sheet with target/topic/activity selection via existing M2 endpoint; mock compatibility; unit tests in `src/modules/chat/tests/api.repository.test.mjs`.
- **`CAMS` (`Campusly-Core`):** branch **`m4b/local-compose-fix`** (from `grp-core-assistant` `0a72f360`), commit **`528bbca1`**: mount messaging signing key/env on local `worker` service in `docker-compose.messaging.yml` (backend already had it; worker failed settings validation with `MESSAGING_ENABLED=true`).
- **`campusly-ai-engine`:** branch **`m4b/frontend-prod-e2e`** (from `grp-ai-engine` `caed7f9`, `m4a-verified`):
  - `b3bf392`: clear root-owned `/tmp/uv-cache` in `Dockerfile` before `USER campusly` (fixes non-root runtime `uv run --no-sync` permission failure).
  - `f2cbd66`: add `scripts/m4b_live_e2e.py` (51-check live 4-repo smoke).
  - Docs/evidence commit: updated [local-full-stack-setup.md](../guides/local-full-stack-setup.md), [roadmap.md](../engineering/roadmap.md), [M3b evidence](../engineering/evidence/M3b.md)/[handoff](M3b.md), [M4b evidence](../engineering/evidence/M4b.md), raw evidence outputs, and local annotated tags **`m3-verified`** / **`m4-verified`**.
- **`campusly-messaging`:** untouched `main` `f8afdf5` (`f8-verified`).

## Reproduce

1. **`cams-h5` verification at `7e08fc4`:**
   ```bash
   cd <cams-h5>
   npm run type-check && npm test && npm run test:push && npm run build:h5
   ```
   Observed: type-check clean, **578 passed**, push **9 passed**, build complete ([cams-h5-check-7e08fc4.txt](../engineering/evidence/cams-h5-check-7e08fc4.txt)).
2. **`campusly-ai-engine` checks at `f2cbd66`:**
   ```bash
   cd <campusly-ai-engine>
   # In a worktree, point uv at the project venv and sibling messaging repo/binaries:
   UV_PROJECT_ENVIRONMENT=<main-repo>/.venv \
   COMPOSE_PROJECT_NAME=campusly-ai-engine \
   CAMPUSLY_MESSAGING_REPO=<workspace>/campusly-messaging \
   PATH="<go-1.25-bin>:$PATH" make check && make verify
   ```
   Observed: ruff/format clean, strict pyright `0 errors`, **117 passed, 1 skipped** ([check-f2cbd66.txt](../engineering/evidence/check-f2cbd66.txt), [verify-f2cbd66.txt](../engineering/evidence/verify-f2cbd66.txt)).
3. **Production container smoke:** per guide Section 7, `docker build -t campusly-ai-engine:m4b .` and `compose.prod.yaml` with local CAMS override; observed uid 10001, no dev minter env, migration `0003_m4_recheck_retention`, `/readyz` 200, `/metrics` present, CAMS → `ai-api:8095` reachable ([ai-prod-container-m4b.txt](../engineering/evidence/ai-prod-container-m4b.txt)).
4. **Live 4-repo E2E:** per guide Sections 5–9; observed **51 passed, 0 failed**, `M4B_LIVE_4REPO_E2E=PASS` ([live-4repo-e2e-m4b.txt](../engineering/evidence/live-4repo-e2e-m4b.txt)).
5. **Live H5 browser smoke:** headless Chrome CDP logs for Draft reply prefill, unanswered note, manual send save prompt, and save-to-knowledge persistence ([cams-h5-browser-e2e-m4b.txt](../engineering/evidence/cams-h5-browser-e2e-m4b.txt)).

## Remaining risks & deferred items

- **Push notification delivery (`notify-leaders`):** still deferred until a push provider is chosen.
- **Durable Core outbox for activity edits during AI Engine outage:** remains the documented M4a limitation (best-effort 2s non-blocking recheck).
- **Owner action needed:** review and push/PR/merge local branches (`cams-h5` `m4/frontend-draft-reply`, `CAMS` `m4b/local-compose-fix`, `campusly-ai-engine` `m4b/frontend-prod-e2e`); tags `m3-verified` / `m4-verified` are local annotated tags on the final evidence commit.
- **Production deploy/publish** not performed; only local Docker Compose production-container smoke.
