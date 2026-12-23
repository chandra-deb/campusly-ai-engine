# V2-M2 ISO datetime parsing follow-up handoff (`campusly-ai-engine`)

- **Branch:** `fix/v2-iso-time-disambiguation`
- **Code commit (verified):** `1c06907` — `Fix ISO datetime range and negative offset disambiguation`
- **Scope:** [time_parse.py](../../src/campusly_ai/proposals/time_parse.py) and [test_personal_assistant.py](../../tests/agents/test_personal_assistant.py).

## Change

- Resolve negative suffixes on ISO datetime candidates by comparing `HH:MM` start/end times: a later clock time remains a time range (`2026-12-26T10:00-12:00` resolves to the local `10:00–12:00` range), while non-range forms remain numeric UTC offsets (`2026-12-26T14:00-05:00` -> `19:00Z`).
- Accept space-separated negative UTC offsets without seconds in both unprefixed and prefixed forms (`2026-12-26 14:00-05:00`, `on 2026-12-26 14:00-05:00`) instead of falling back to date or single-time parsing and silently dropping the offset.
- Added regression coverage for `T` ranges ending at or before 14:00, prefixed/unprefixed space-form negative offsets, space-separated ranges, and positive offsets.

## Verification at `1c06907`

- `make check`: passed ([check-1c06907.txt](../engineering/evidence/check-1c06907.txt)).
- `COMPOSE_PROJECT_NAME=campusly-ai-engine make verify`: **143 passed, 2 skipped** in 62.36s ([verify-1c06907.txt](../engineering/evidence/verify-1c06907.txt)). The 2 skips remain the opt-in live LLM smoke and live Messaging `410` E2E tests.

## Notes

- No contract, ADR, schema, or migration changes.
- Follows review of PR #6; ready to merge into `grp-ai-engine`.
