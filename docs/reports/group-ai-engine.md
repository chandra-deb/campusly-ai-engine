# Design and Verification of the Campusly AI Engine: Durable Event Consumption, Grounded Group Answering, and Cross-Group Isolation

Living technical report, M1. Implemented and locally verified at code/test revision `28c9469` (`28c946950d84f86d60e2a452699a0cc65a44d731`) on base branch `grp-ai-engine`, with the local full-stack guide added at `21e2738` and the documentation/verification gate structure established on top of `21e2738`. Raw deterministic verification outputs for `28c9469` are recorded unchanged in [check-28c9469.txt](../engineering/evidence/check-28c9469.txt) and [verify-28c9469.txt](../engineering/evidence/verify-28c9469.txt); see [M1 evidence](../engineering/evidence/M1.md), [M1 handoff](../handoff/M1.md), [founding decisions](../decisions/foundation.md), [LLM output is untrusted](../blogs/llm-output-is-untrusted.md), and [Chapter 1](../learning/01-f8-intake-queue-and-grounding.md). **M1 is IMPLEMENTED, TESTED, and VERIFIED locally within its documented scope; OWNER ACCEPTANCE REQUIRED.** Teach-back, M2 leader-panel APIs, M3 real `CAMS` Core integration, M4 DM draft replies, and controlled latency/accuracy evaluation remain separate and pending.

## Abstract

Campusly student organizations spend substantial organizer time repeating answers in large activity groups while students wait for replies that are already published on the activity page or previously stated by leaders. Placing an LLM agent directly inside the core business monolith or subscribing it to ephemeral WebSocket hints introduces three structural failure modes: prompt injection gains broad database reach, worker crashes during multi-second inference drop room events, and unvalidated model output can fabricate facts, leak private registration status into group chat, or cross organization boundaries.

`campusly-ai-engine` isolates the assistant into a dedicated Python (`asyncio` + FastAPI + SQLAlchemy 2.x + `asyncpg`) service with its own PostgreSQL database. In M1, the engine integrates directly with the frozen **Messaging Schema v6 (F8)** durable event consumption contract using multi-room `agent` principals (`events:consume`, `kind == "agent"`), transactional `(subscription_id, event_id)` deduplication, and sub-second Messaging acknowledgement decoupled from an internal leased/fenced PostgreSQL `runs` queue (`FOR UPDATE SKIP LOCKED`, UUID `lease_token`, smart per-sender coalescing, and per-group serialization). Every outbound answer and knowledge mutation passes through deterministic grounding validators (`validate_answer`, `validate_knowledge`, `build_message_metadata`) against live Core allowlists (`extra="forbid"`) and org-scoped knowledge/conflict state. Against real PostgreSQL 15.16 and strict Schema v6 / Core / Model fakes at `28c9469`, `make check` (`ruff`, `pyright` strict) exited `0` and `make verify` passed **83/83** automated tests (with 1 opt-in live LLM test skipped by default). Separate opt-in live verification exercised OpenCode Go `deepseek-v4.1-flash` and a full multi-repo round-trip against Go `campusly-messaging` Schema v6 (`f8-verified`) and `cams-h5`. These are functional and boundary-correctness results; no production latency, accuracy, or scale benchmark is claimed in M1.

## Motivation and engineering questions

Student group chats combine high chatter density with recurring factual questions ("do we need a laptop?", "when does registration close?", "can we submit in Java?"). Four engineering questions govern the M1 architecture:

1. **Durable intake without blocking rooms:** How does an AI worker consume events reliably across many rooms over Messaging Schema v6 (F8) without holding Messaging leases across multi-second LLM calls or re-processing messages after crashes, redactions, or `410 cursor_expired` retention trims?
2. **Deterministic grounding over untrusted models:** How can the engine guarantee that an ungrounded reply, a hallucinated citation, a personal-status leak, or a disputed fact cannot reach the group even if the LLM ignores prompt instructions?
3. **Silent leader learning and conflict separation:** How can leader replies become reusable knowledge automatically — including across sibling groups of the same organization — without polluting clean knowledge with Core-fact contradictions, leaking cross-room message jump links, or spamming the chat with closed-loop bot confirmations?
4. **Strict service isolation:** How can Core, Messaging, and AI Engine interact with zero shared database access so AI outages never degrade chat or Core APIs?

## Architecture and trust boundaries

```mermaid
flowchart LR
    H5["cams-h5 (Live API + WS)"] -->|"User JWT"| CORE["Core (CAMS / demo-core)"]
    H5 -->|"human messaging+jwt"| MSG["campusly-messaging (Schema v6 / F8)"]
    CORE -->|"Core->AI Ed25519 JWT (campusly-ai-v1)"| API["AI Engine API (FastAPI :8095)"]
    API --> AIDB[("AI Engine PostgreSQL")]
    MSG -->|"F8 /v1/subscriptions* (agent messaging+jwt)"| F8["F8Consumer (sub-second ack)"]
    F8 -->|"tx: processed_events + runs"| AIDB
    AIDB -->|"SKIP LOCKED leased claim"| WORKER["Question & Leader Run Workers"]
    WORKER -->|"AI->Core Ed25519 JWT (campusly-core-ai-tools-v1)"| CORE
    WORKER -->|"OpenAI-compatible API"| LLM["LLM Provider (OpenCode Go / DeepSeek)"]
    WORKER -->|"validate_answer + metadata v1 -> POST /messages"| MSG
```

### Data ownership

| Layer | Authoritative owner | Access rule |
| --- | --- | --- |
| Users, orgs, activities, permissions, group-to-activity links, credential minting | Core (`CAMS`; `demo-core` stub in M1) | AI reads strict `extra="forbid"` public views over Ed25519 `/ai-tools/v1/*`; never connects to Core DB. |
| Conversations, membership, manager roles, canonical messages, redactions, F8 durable streams | Messaging (`campusly-messaging`) | AI acts as multi-room `kind=agent` principal (`events:consume history send members:read`); never connects to Messaging DB. |
| Assistant group bindings/settings, `(subscription_id, event_id)` dedupe, `runs` queue, `knowledge_items`, `escalations` | AI Engine (`campusly-ai-engine`) | Owned exclusively in `campusly_ai` PostgreSQL (`0001_initial`). |

## Key mechanisms verified in M1

### 1. Multi-room F8 durable intake & recovery
`F8Consumer` ([f8_consumer.py](../../src/campusly_ai/intake/f8_consumer.py)) discovers every distinct `agent_sub` registered in `groups`, ensures one member-scoped Schema v6 subscription per `agent_sub` (`create_subscription`), leases bounded batches, resolves `(group_id, org_id)` strictly from trusted `LeasedDelivery.conversation_id`, and dispatches by versioned `event_type`:
- `message.created.v1`: classifies non-redacted messages through chatter-first triggers, updates leader `@assistant pause/resume`, and enqueues `question` / `leader_statement` runs in one short transaction; tombstones trigger pending-run cancellation and knowledge retraction.
- `message.redacted.v1`: cancels pending runs containing the recalled message and soft-removes knowledge sourced from it (`remove_items_by_source_message`).
- `member.removed.v1` / `conversation.deleted.v1`: when targeting the agent itself (or room deletion), deletes the local `groups` row (cascading runs, knowledge, and escalations).
- Unknown `event_type`: recorded in `processed_events` and acknowledged without crashing.
- `CoreUnavailable` during intake: `nack(..., action="retry")` without marking `processed_events`, preserving at-least-once delivery.
- `410 cursor_expired`: inspects subscription watermarks, resyncs active groups via `poll_group`, then explicitly calls `POST /v1/subscriptions/{sub_id}/reset`.

### 2. PostgreSQL leased/fenced run queue
`execution/queue.py` ([queue.py](../../src/campusly_ai/execution/queue.py)) separates delivery durability from LLM execution:
- **Per-sender coalescing (`enqueue_question`):** appends rapid follow-up messages from the same `(group_id, sender)` onto an existing `pending` run (`maybe = old_maybe AND new_maybe`), using a short `0.8s` window for complete questions/`@assistant` mentions and `4.0s` for fragments.
- **Per-group serialization & parallel rooms (`claim_next`):** excludes any `group_id` holding an unexpired `running` lease while allowing other groups to execute in parallel via `FOR UPDATE SKIP LOCKED`.
- **Token fencing (`complete` / `fail`):** every state transition predicates on `(Run.id == lease.run_id, Run.status == "running", Run.lease_token == lease.token)`. A slow worker whose lease was reclaimed cannot overwrite the replacement worker's outcome.
- **Zero DB transactions across network I/O:** run handlers open short read/write transactions around Core, Messaging, and LLM calls, never across them.

### 3. Deterministic grounding, cross-group sharing & conflict isolation
- **Question runs ([question_run.py](../../src/campusly_ai/agents/question_run.py), [validation.py](../../src/campusly_ai/agents/validation.py)):** load local knowledge, same-org activity knowledge, and org-scoped open conflicts touching visible items (`open_org_conflicts_touching`). During model execution, `lookup_activity(name)` searches published activities and — strictly for activities where `act.org_id == group.org_id` — hydrates `same_org_knowledge` and `open_conflicts` inside `ActivityLookupResult`. Other-org activities return public details only and always append `"For anything else, ask its organizers."`. `validate_answer()` enforces every citation against trusted context, forces `confirming` on conflicted items, blocks ungrounded answers, and serializes `cams-h5` `v: 1` metadata validated against Messaging Schema v6 bounds. Replies post with deterministic `client_key = f"q-{first_msg.id}"` and `reply_to_seq = last_msg.seq`.
- **Leader runs ([leader_run.py](../../src/campusly_ai/agents/leader_run.py)):** inspect non-chatter leader messages (plus direct replies to open escalations), validate extracted `add`/`supersede`/`resolve_pending` mutations strictly against local group items (same-org sibling items are read-only for conflict checking), resolve matching open escalations silently (zero closed-loop bot replies), store Core-fact and cross-group contradictions separately as `conflict` escalations, and notify leaders once per escalation via idempotent `notify_leaders`.

## Verification summary (M1 at `28c9469`)

Full machine outputs and environment details are recorded in [M1 evidence](../engineering/evidence/M1.md), [check-28c9469.txt](../engineering/evidence/check-28c9469.txt), and [verify-28c9469.txt](../engineering/evidence/verify-28c9469.txt):

- **Static checks (`make check`):** `ruff check .` (0 errors), `ruff format --check .` (clean), `pyright` strict on `src/` (`0 errors, 0 warnings`).
- **Automated suite (`make verify`):** **83 passed, 1 skipped** against PostgreSQL 15.16 (`campusly_ai_test`), covering schema constraints (`test_schema.py`), queue coalescing/serialization/fencing/backoff (`test_queue.py`), Ed25519 JWT auth (`test_tokens.py`), Core→AI API (`test_groups.py`), Messaging Schema v6 client & metadata bounds (`test_client.py`), F8 intake/dedupe/redaction/expiry/outage + poller fallback (`test_intake.py`), trigger classification (`test_triggers.py`), Core client allowlists & `AgentTokenCache` (`test_client.py`), knowledge/conflict store (`test_store.py`), answer validation (`test_validation.py`), gateway prompts/tools (`test_gateway.py`), leader runs including cross-group conflicts (`test_leader_run.py`), question runs including same-org lookup & isolation (`test_question_run.py`), and end-to-end F8 worker tick (`test_end_to_end.py`).
- **Opt-in live checks (separate from deterministic gate):** Live OpenCode Go `deepseek-v4.1-flash` smoke test passed (`tests/agents/test_gateway.py -m live`), and a live multi-repo round-trip against Go `campusly-messaging` Schema v6 (`f8-verified`) + `cams-h5` (`grp-h5-assistant`) delivered `message.created.v1` over an F8 subscription and posted a grounded `reply_to_seq` + `metadata v1` answer.

## Limitations and next milestones

- **No real `CAMS` Core integration yet:** M1 runs live manual testing against `demo-core` (`python -m campusly_ai demo-core`) and `DevMessagingTokenMinter` until M3 wires real `/ai-tools/v1/*` and `mint_agent_token` in `CAMS`.
- **No leader-panel HTTP APIs yet:** Knowledge list/add/edit/Undo, open-question dismiss, 1-tap conflict resolution, and group settings endpoints are **PROPOSED** for M2.
- **No DM `Draft reply` or retention sweeps yet:** Private DM drafting, activity-edit conflict re-checks, and `processed_events`/`runs` housekeeping sweeps are **PROPOSED** for M4.
- **No benchmark or accuracy study yet:** No latency percentiles, prompt-injection red-team pass rates, or false-positive chatter rates are claimed until an evaluation runs under a frozen [experiments protocol](../experiments/protocol.md).
- **Owner acceptance pending:** M1 is locally verified only; owner acceptance, teach-back, and M2 authorization remain separate.
