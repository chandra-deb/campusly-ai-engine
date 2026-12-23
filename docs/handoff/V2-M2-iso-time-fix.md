# V2-M2 ISO datetime parsing fix handoff (`campusly-ai-engine`)

- **Branch:** `fix/v2-iso-time-parse`
- **Code commit (verified):** `6947c07` — `Fix ISO datetime parsing in time_parse`
- **Scope:** [time_parse.py](../../src/campusly_ai/proposals/time_parse.py) and [test_personal_assistant.py](../../tests/agents/test_personal_assistant.py).

## Change

- Parse full ISO-8601 datetimes (`T`/space separators, `Z`/numeric offsets, fractional seconds, and naive timestamps interpreted in `CAMPUSLY_AI_DEFAULT_TIMEZONE`) via `datetime.fromisoformat` before falling back to natural-language regexes.
- Preserve existing natural-language date/range parsing, including ISO-date + range and `T`-separated ranges.
- Added regression coverage for UTC, offset, naive, space-separated, prefixed, and `T`-range ISO datetime inputs.

## Verification at `6947c07`

- `make check`: passed ([check-6947c07.txt](../engineering/evidence/check-6947c07.txt)).
- `COMPOSE_PROJECT_NAME=campusly-ai-engine make verify`: **142 passed, 2 skipped** in 62.30s ([verify-6947c07.txt](../engineering/evidence/verify-6947c07.txt)).

## Notes

- No contract, ADR, or schema changes.
- PR targets `grp-ai-engine`; merge and milestone tag remain owner gates.
