# Evaluation & Benchmark Protocol

**Status:** `PROPOSED` (pre-measurement protocol; no frozen evaluation dataset or benchmark result exists in M1).

Before publishing any claim about answer accuracy, grounding faithfulness, chatter false-positive rate, conflict detection recall, or end-to-end answer latency in `campusly-ai-engine`, freeze a run manifest under `docs/experiments/<milestone>/` following these rules.

---

## 1. Separation of Concerns

Keep three measurements distinct — never collapse them into one score:

1. **Deterministic engine boundary correctness (`make verify`):** Zero-LLM automated tests proving auth, F8 deduplication/recovery, queue lease fencing, metadata bounds, cross-org isolation, and deterministic `validate_answer` / `validate_knowledge` downgrades. These are correctness invariants, not experiments.
2. **Grounding, trigger & extraction quality (offline labeled corpus):** Reproducible evaluation of real LLM models (e.g., `deepseek-v4.1-flash` vs. alternatives) on a frozen JSONL scenario corpus covering:
   - Grounded factual answers (single activity, 2–3 covered activities, same-org cross-group knowledge)
   - Honest `undecided` / `passed-on` / `already-escalated` / `confirming`
   - Privacy & isolation traps (`personal-status`, other-student `decline`, other-org `public-only`, adversarial prompt injection inside `<untrusted_message>`)
   - Chatter suppression (false-positive reply rate on social chatter, `"same"`, `"+1"`, peer `@mentions`, leader-already-replied threads)
   - Leader extraction precision/recall (clean `answer`/`pending`, supersession, Core-fact conflict, cross-group leader conflict)
3. **End-to-end delivery latency (live F8 stack):** Measured from Messaging `Send` commit (`message.created.v1`) through F8 `lease` → `runs` queue coalescing → Core tool fetch → LLM inference → `POST /messages` reply commit, recording sub-phase timestamps (`coalesce_wait_ms`, `core_fetch_ms`, `llm_ms`, `messaging_send_ms`, `total_ms`) separately so fixed coalescing delay is never confused with model or DB latency.

---

## 2. Freezing & Provenance Requirements

Every evaluation run must commit or archive:
- **Pinned revisions:** Exact Git SHAs of `campusly-ai-engine` (and `campusly-messaging` / `CAMS` if live), Python/uv versions, model identifier, provider base URL, temperature/max-token settings, and `settings.py` coalescing/budget values.
- **Frozen dataset hash:** SHA-256 of the input scenario corpus before execution (never edit test cases after seeing failures without versioning a new corpus).
- **Raw outputs preserved:** Save every raw model decision, post-`validate_answer` normalized decision, failure, timeout, and retry without cherry-picking or silently dropping provider errors.
- **Falsifiers named upfront:** Every report must state what error rate or boundary breach would falsify the hypothesis (for example, any cross-org knowledge citation or personal-status leak after `validate_answer` is an unconditional correctness failure regardless of aggregate accuracy).
