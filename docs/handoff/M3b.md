# M3b handoff • `cams-h5` M2/M3 wiring + live 4-repo E2E

Scope: `cams-h5` M2/M3 frontend wiring plus live 4-repository E2E (`campusly-messaging` + `CAMS` + `campusly-ai-engine` production compose + `cams-h5`) retiring `demo-core` and `DevMessagingTokenMinter` from the live path.

**IMPLEMENTED, TESTED, and VERIFIED locally; PRs open pending review/merge.**

## Git orientation across repositories

- **`cams-h5`:** `grp-h5-assistant` at `ad60ce1` (PR #77 merged M2 Leader Panel + M3 assistant enablement/linked activities/viewer statuses). Final live E2E ran on M4b branch `m4/frontend-draft-reply` PR #78 head `c6d2a0c` (initial browser/screenshot captures at `629d483`).
- **`CAMS` (`Campusly-Core`):** `grp-core-assistant` at `0a72f360` (PR #112 M4a) plus local compose fix `528bbca1` on `m4b/local-compose-fix` (PR #113; worker signing key mount).
- **`campusly-messaging`:** untouched `main` at `f8afdf5` (`f8-verified`); local compose stack ports 28094–28097.
- **`campusly-ai-engine`:** baseline `grp-ai-engine` `caed7f9` (`m4a-verified`); M4b branch `m4b/frontend-prod-e2e` (PR #3) contains Dockerfile fix `b3bf392`, E2E script `f2cbd66`, review fixture fix `ba8d6b6`, updated [local-full-stack-setup.md](../guides/local-full-stack-setup.md), M3b/M4b evidence + handoff.

## Reproduce

1. Start Messaging, CAMS (messaging + AI overrides), AI Engine prod compose, and H5 per [local-full-stack-setup.md](../guides/local-full-stack-setup.md). Section 9 now creates a fresh-DB org/activity fixture explicitly.
2. Run `cams-h5` checks at `c6d2a0c`:
   ```bash
   cd <cams-h5>
   npm run type-check && npm test && npm run test:push && npm run build:h5
   ```
   Observed: type-check clean, **585 passed**, push **9 passed**, build complete ([cams-h5-check-c6d2a0c.txt](../engineering/evidence/cams-h5-check-c6d2a0c.txt)).
3. Run live 4-repo smoke:
   ```bash
   cd <campusly-ai-engine>
   .venv/bin/python scripts/m4b_live_e2e.py
   ```
   Observed: **51 passed, 0 failed**, `M4B_LIVE_4REPO_E2E=PASS`, script-provisioned fixture `org=4`/`activity=3` ([live-4repo-e2e-m4b.txt](../engineering/evidence/live-4repo-e2e-m4b.txt)).
4. Browser UI smoke output is archived in [cams-h5-browser-e2e-m4b.txt](../engineering/evidence/cams-h5-browser-e2e-m4b.txt); compressed live screenshots are in `cams-h5` `docs/screenshots/m4b-live/`.

## Remaining risks & deferred items

- PRs open awaiting review/merge: Frontend #78, Core #113, AI Engine #3. Local tags `m3-verified` / `m4-verified` remain at `3a1a87d`.
- Push notification provider delivery (`notify-leaders`) remains deferred.
- Durable Core outbox for activity edits during an AI Engine outage remains a documented M4a limitation.
- Browser UI smoke used a temporary headless Chrome CDP driver (raw output and screenshots archived in repos).
