# V2-M2 Proposal `hydrated_entities` handoff (`campusly-ai-engine`)

- **Branch:** `feat/v2-proposal-hydrated-entities` (branched from `grp-ai-engine` `fee2b51`)
- **Code commit (verified):** `2fc18df` — `Expose ProposalRevision.hydrated_entities on ProposalDetailOut`
- **Scope:** [v2_models.py](../../src/campusly_ai/core/v2_models.py), [store.py](../../src/campusly_ai/proposals/store.py), and [test_v2_personal_assistant_api.py](../../tests/api/test_v2_personal_assistant_api.py).

## Change

- Added `hydrated_entities: HydratedEntities = Field(default_factory=HydratedEntities)` to `ProposalDetailOut` matching the frozen contract in PR #13 ([core-ai-tools-v2.md](../contracts/core-ai-tools-v2.md) §6.2, [engine-api.md](../contracts/engine-api.md) §5.3 & §5.5).
- Updated `proposal_to_detail_out` to validate and serialize persisted `ProposalRevision.hydrated_entities` on `GET /v1/proposals/{proposal_id}` (latest and `?revision=N`) and `POST /v1/proposals/{proposal_id}/finalize-decision`, degrading gracefully with a formatted warning (`invalid_proposal_hydrated_entities proposal_id=... revision=...`) if a stored JSONB row is malformed.
- Added real-PostgreSQL API tests covering multi-revision `r1`/`r2` snapshot preservation, `finalize-decision` passthrough, and empty/corrupted JSONB resilience including formatted warning log assertions.

## Verification at `2fc18df`

- `make check`: passed (`ruff check`, `ruff format --check`, strict `pyright`: `0 errors, 0 warnings, 0 informations`) ([check-2fc18df.txt](../engineering/evidence/check-2fc18df.txt)).
- `COMPOSE_PROJECT_NAME=campusly-ai-engine CAMPUSLY_MESSAGING_REPO=/home/reefat/stproject/campusly-messaging-engine make verify`: **144 passed, 1 skipped** (opt-in live LLM smoke) in 46.21s ([verify-2fc18df.txt](../engineering/evidence/verify-2fc18df.txt)).

## Notes

- No schema or migration changes (`proposal_revisions.hydrated_entities` JSONB was already persisted by V2-M2).
- Companion PR in `Campusly-Core` (#115) proxies `ProposalDetailOut.hydrated_entities` (`extra="forbid"`); deploy/merge `Campusly-Core` PR #115 ahead of `campusly-ai-engine` PR #14.
