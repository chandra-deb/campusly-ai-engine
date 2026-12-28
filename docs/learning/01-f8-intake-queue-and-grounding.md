# Chapter 1 — Five Ways a Naive AI Bot Breaks a Group Chat: F8 Intake, Leased Queues & Deterministic Grounding

> **Field guide, Chapter 1.** Prerequisite: [engineering constitution](../engineering/constitution.md), [founding decisions](../decisions/foundation.md), and `campusly-messaging` [Chapter 10: Durable Event Consumption](../../../campusly-messaging/docs/learning/10-durable-event-consumption.md) (for the upstream Messaging Schema v6 contract). This chapter reads the M1 implementation at code/test revision `28c9469` (`28c946950d84f86d60e2a452699a0cc65a44d731`) on base branch `grp-ai-engine`. Every Python and SQL `file:line` citation in this chapter matches `28c9469`.
>
> **Status, stated honestly.** M1 is **IMPLEMENTED, TESTED, and VERIFIED locally** at `28c9469`. Verification evidence and raw outputs are recorded in [M1 evidence](../engineering/evidence/M1.md); this chapter deliberately avoids claiming production latency or accuracy benchmarks. Local verification is not owner acceptance, and this chapter claims no owner acceptance, teach-back, or production deployment.
>
> **Companion documents.** [Founding decisions](../decisions/foundation.md), [Core AI-tools contract](../contracts/core-ai-tools.md), [Engine API & metadata contract](../contracts/engine-api.md), [M1 evidence](../engineering/evidence/M1.md), [M1 handoff](../handoff/M1.md), [living technical report](../reports/group-ai-engine.md), and the companion essay [Why LLM output is untrusted input](../blogs/llm-output-is-untrusted.md).

---

## 1. The story: five traps between a chat message and a trustworthy reply

Connecting an LLM to a group chat looks deceptively easy in a weekend prototype: subscribe to messages, stuff recent chat + activity info into a prompt, and post the model's answer back to the room. Five concrete failure traps explain why that naive loop breaks in real student groups — and each trap maps directly to an architectural boundary in `campusly-ai-engine`.

### Trap 1 — Holding an F8 Messaging lease across LLM inference
Messaging Schema v6 enforces **strict per-conversation FIFO**: at most one active delivery lease may exist per `(subscription, conversation)`. If an AI worker held its Messaging F8 lease open while waiting 4 seconds to coalesce a student's multi-message burst and another 10–25 seconds for LLM tool calls and inference, two things break immediately:
1. Every subsequent event in that room — including a leader's answer, `@assistant pause`, or a 30-second `message.redacted.v1` recall — stalls behind the busy F8 lease.
2. Any slow inference call expires the 30-second `visibility_ms` window, causing Messaging to reclaim and redeliver the event while the first worker is still mid-inference.

**The M1 boundary:** Decouple **event intake** from **run execution**. `F8Consumer._process_delivery()` ([f8_consumer.py:137-235](../../src/campusly_ai/intake/f8_consumer.py#L137-L235)) classifies the event, persists `(subscription_id, event_id)` in `processed_events`, updates pause/redaction state, and enqueues work in `runs` inside **short PostgreSQL transactions**, then `consume_agent()` immediately sends `POST /v1/subscriptions/{sub_id}/ack` ([f8_consumer.py:295-301](../../src/campusly_ai/intake/f8_consumer.py#L295-L301)). Messaging leases stay sub-second. If Core is temporarily unavailable during intake (`CoreUnavailable`), `_process_delivery()` returns `False` without recording `processed_events`, and `consume_agent()` explicitly `nack(..., action="retry", retry_after_ms=2000)`s the delivery so no event is ever lost ([f8_consumer.py:276-291](../../src/campusly_ai/intake/f8_consumer.py#L276-L291)).

### Trap 2 — Duplicate work, race-prone coalescing, and stale-worker overwrites
Once intake enqueues runs into PostgreSQL, a multi-worker pool faces four queue hazards:
- A student sends `"Hey quick question"` followed 1 second later by `"do we need a laptop?"` — naive per-message execution posts two replies.
- Two workers claim two different messages in the same group concurrently and post contradictory answers out of order.
- A worker stalls past its 60-second lease; a replacement worker reclaims the run and finishes it; the first worker wakes up and calls `complete()`, overwriting the final row — or posts a duplicate message into chat.
- A student recalls a message within Messaging's 30-second window while its run is still waiting in the coalescing window.

**The M1 boundary:** `execution/queue.py` ([queue.py:42-292](../../src/campusly_ai/execution/queue.py#L42-L292)) solves all four inside PostgreSQL:
- `enqueue_question()` locks any existing `pending` question run for `(group_id, sender)` with `FOR UPDATE`, appends the follow-up message (deduplicating by message ID), combines `maybe = old_maybe AND new_maybe`, and pushes `not_before` by `0.8s` (complete question / `@assistant` mention) or `4.0s` (fragment) ([queue.py:42-86](../../src/campusly_ai/execution/queue.py#L42-L86)).
- `claim_next()` excludes any `group_id` that currently holds an unexpired `running` lease (`busy_groups` subquery) while selecting eligible `pending` or expired-`running` rows with `FOR UPDATE SKIP LOCKED`, minting a fresh UUID `lease_token` ([queue.py:186-240](../../src/campusly_ai/execution/queue.py#L186-L240)). Unrelated groups still run in parallel.
- `complete()` and `fail()` fence every update on `(Run.id == lease.run_id, Run.status == "running", Run.lease_token == lease.token)` ([queue.py:243-292](../../src/campusly_ai/execution/queue.py#L243-L292)); a database `CHECK` constraint `(lease_token IS NULL) = (leased_until IS NULL)` enforces lease-pair consistency in SQL ([0001_initial.py:92-94](../../migrations/versions/0001_initial.py#L92-L94)).
- Even if a slow worker already posted to Messaging before losing its lease, `question_run` sends with deterministic `client_key = f"q-{first_msg.id}"` ([question_run.py:299-310](../../src/campusly_ai/agents/question_run.py#L299-L310)), so Messaging returns `200` on identical replay or `409 key_conflict` (caught and suppressed) rather than duplicating the message.
- On `message.redacted.v1`, `handle_redaction()` removes the recalled message from any pending run (marking single-message runs `done`) and soft-removes knowledge sourced from that message ([handler.py:159-170](../../src/campusly_ai/intake/handler.py#L159-L170), [queue.py:149-183](../../src/campusly_ai/execution/queue.py#L149-L183)).

### Trap 3 — Noisy chatter triggers and closed-loop bot spam
In active student groups, 80%+ of messages are `"ok"`, `"thanks"`, `"+1"`, `"same"`, emoji, or peer-to-peer banter (`"@Vishnu are you coming?"`). Calling an LLM on every message wastes budget and creates false-positive interruptions; posting `"Answered by Chandra!"` every time a leader resolves an escalation adds double noise on top of Messaging's own notifications.

**The M1 boundary:** `intake/triggers.py` ([triggers.py:118-199](../../src/campusly_ai/intake/triggers.py#L118-L199)) applies deterministic chatter-first rules before any LLM call:
1. Redacted tombstones and `agent` senders are ignored unconditionally (preventing bot-to-bot loops).
2. Leader-only `@assistant pause ...` / `@assistant resume` commands update `groups.paused_until`; student pause attempts are ignored.
3. `mode == "off"` suppresses both questions and leader extraction.
4. `_CHATTER_RE` filters social acknowledgements **before** leader extraction — except when a leader posts a direct `reply_to_seq` (where `"Yes"` or `"No"` answers an open escalation).
5. Messages `@mention`ing non-leader human peers without mentioning a leader or `@assistant` are ignored.
6. Clear complete questions (`?` with `>= 4` words) in single-activity groups skip the extra detector LLM call and go straight to the main answer run.
7. Leader runs update `knowledge_items` and close matching open escalations **silently**, never posting a closed-loop bot message ([leader_run.py:317-333](../../src/campusly_ai/agents/leader_run.py#L317-L333)).

### Trap 4 — Untrusted LLM output, hallucinated citations, and privacy leaks
An LLM given raw chat text can be prompt-injected, hallucinate an activity fact, cite a non-existent ID, or try to answer `"Am I registered?"` in a public-invite group.

**The M1 boundary:**
- Every Core tool response (`GroupContext`, `PublicActivity`, `ActivityRef`, `AgentCredential`) validates with `ConfigDict(extra="forbid")` ([core/models.py:12-82](../../src/campusly_ai/core/models.py#L12-L82)), failing closed (`CoreContractError`) if Core ever leaks extra fields.
- Every chat message sent to the LLM is wrapped inside `<untrusted_message>` tags (`agents/prompts.py`).
- `validate_answer()` ([validation.py:28-209](../../src/campusly_ai/agents/validation.py#L28-L209)) verifies every `activity` and `knowledge` citation against trusted context, substitutes fixed server copy for `personal-status` and `decline`, downgrades ungrounded or bad-ref answers to `passed-on` (or `public-only` for other-org activities), enforces `"For anything else, ask its organizers."` on other-org answers, and forces `confirming` whenever any cited item touches an open conflict.
- `build_message_metadata()` ([validation.py:212-285](../../src/campusly_ai/agents/validation.py#L212-L285)) validates every Messaging Schema v6 wire bound (`validate_metadata()`, [messaging/models.py:61-125](../../src/campusly_ai/messaging/models.py#L61-L125)) before sending.

### Trap 5 — Same-org sharing vs. cross-group conflict & cross-org isolation
If `Code Sprint 2026` learns `"Java is fine"` from a leader, sibling group `CESS Members` (same `org_id`) should answer that question too — even if `Code Sprint 2026` isn't linked directly and is discovered via `lookup_activity("Code Sprint")`. Conversely, if a leader in `CESS Members` contradicts that statement, **both** groups must immediately stop stating the old answer as settled truth and switch to `Confirming` — while **never** letting group B mutate group A's knowledge rows, never exposing group A's `messageId` as a broken jump link in group B, and never leaking knowledge to a different organization (`org-debate`).

**The M1 boundary:**
- `active_org_activity_items()` ([store.py:37-59](../../src/campusly_ai/knowledge/store.py#L37-L59)) filters strictly on `(org_id == group.org_id, activity_id IN ids, superseded_by IS NULL, removed_at IS NULL)`.
- `open_org_conflicts_touching()` ([store.py:338-362](../../src/campusly_ai/knowledge/store.py#L338-L362)) joins `escalations` to `groups` on `Group.org_id == org_id` using PostgreSQL array overlap (`&&`) over `knowledge_item_ids`, surfacing open conflicts across sibling groups in both `question_run` and `leader_run`.
- `question_run`'s `lookup()` callback ([question_run.py:205-269](../../src/campusly_ai/agents/question_run.py#L205-L269)) returns `ActivityLookupResult(activity, same_org_knowledge, open_conflicts)` only when `act.org_id == group.org_id`, and returns bare `ActivityLookupResult(activity)` for any other organization.
- `validate_knowledge()` ([leader_run.py:68-121](../../src/campusly_ai/agents/leader_run.py#L68-L121)) restricts `supersede` and `resolve_pending` to `local_active_by_id` while allowing `conflicts` to reference `conflict_visible_ids` (`local ∪ org_knowledge`).
- `build_message_metadata()` emits `messageId` only for `local_knowledge`, omitting it for `org_knowledge` ([validation.py:239-265](../../src/campusly_ai/agents/validation.py#L239-L265)).

---

## 2. Invariant summary

| ID | Invariant | Enforced at |
| --- | --- | --- |
| **I1** | **Trusted context derivation:** `(group_id, org_id, agent_sub)` comes exclusively from `LeasedDelivery.conversation_id` + `groups`; never from model output. | [f8_consumer.py:118-135](../../src/campusly_ai/intake/f8_consumer.py#L118-L135) |
| **I2** | **Idempotent F8 intake & fail-closed expiry:** `(subscription_id, event_id)` deduplication survives redelivery; `CoreUnavailable` nacks without marking processed; unknown `event_type`s are ignored; `410 cursor_expired` resyncs history before calling explicit `reset`. | [f8_consumer.py:63-116](../../src/campusly_ai/intake/f8_consumer.py#L63-L116), [f8_consumer.py:251-301](../../src/campusly_ai/intake/f8_consumer.py#L251-L301) |
| **I3** | **Fenced per-group run execution:** At most one active `running` lease per `group_id`; `complete`/`fail` fence on UUID `lease_token`; no DB transaction spans LLM/HTTP I/O; outbound sends use deterministic `client_key = f"q-{first_msg.id}"`. | [queue.py:186-292](../../src/campusly_ai/execution/queue.py#L186-L292), [question_run.py:299-310](../../src/campusly_ai/agents/question_run.py#L299-L310) |
| **I4** | **Deterministic grounding & privacy gate:** Ungrounded or bad-citation answers downgrade to `passed-on`/`public-only`; `personal-status` and `decline` use fixed server copy; metadata satisfies every Schema v6 wire limit before `POST /messages`. | [validation.py:28-285](../../src/campusly_ai/agents/validation.py#L28-L285), [messaging/models.py:61-125](../../src/campusly_ai/messaging/models.py#L61-L125) |
| **I5** | **Same-org sharing, conflict blocking & cross-org isolation:** Sibling org groups share activity knowledge read-only without `messageId` leaks, propagate open conflicts across the org, and never expose knowledge to another organization. | [store.py:37-59](../../src/campusly_ai/knowledge/store.py#L37-L59), [store.py:338-362](../../src/campusly_ai/knowledge/store.py#L338-L362), [question_run.py:205-269](../../src/campusly_ai/agents/question_run.py#L205-L269), [leader_run.py:68-121](../../src/campusly_ai/agents/leader_run.py#L68-L121) |
| **I6** | **Strict Ed25519 service auth & allowlists:** Core→AI (`campusly-ai-v1`, `EdDSA`, `<= 600s`, `±5s` leeway), AI→Core (`campusly-core-ai-tools-v1`, `<= 300s`), and Core `extra="forbid"` response parsing all fail closed. | [core_tokens.py:55-117](../../src/campusly_ai/auth/core_tokens.py#L55-L117), [ai_tokens.py:27-64](../../src/campusly_ai/auth/ai_tokens.py#L27-L64), [core/models.py:12-82](../../src/campusly_ai/core/models.py#L12-L82) |

---

## 3. Diagrams

### 3.1 Two-stage intake and execution lifecycle

```mermaid
sequenceDiagram
    participant MSG as campusly-messaging (F8)
    participant F8 as F8Consumer
    participant DB as AI PostgreSQL
    participant W as Worker (_execute_one)
    participant CORE as Core (/ai-tools/v1)
    participant LLM as DeepSeek (PydanticAIGateway)

    F8->>MSG: POST /v1/subscriptions/{sub_id}/lease
    MSG-->>F8: LeasedDelivery (message.created.v1, lease_token)
    F8->>CORE: GET /ai-tools/v1/groups/{group_id} + public_activity (outside DB tx)
    F8->>DB: TX: INSERT processed_events + classify + enqueue_question(runs)
    F8->>MSG: POST /v1/subscriptions/{sub_id}/ack (sub-second!)

    Note over DB,W: After coalesce window (0.8s complete / 4.0s fragment)
    W->>DB: TX: claim_next (FOR UPDATE SKIP LOCKED, 1 running per group)
    W->>CORE: Fetch covered activities + user names (outside DB tx)
    W->>LLM: answer(ctx, lookup=lookup_activity)
    LLM-->>W: raw AnswerDecision (untrusted)
    W->>W: validate_answer() + build_message_metadata() + validate_metadata()
    W->>DB: Re-check group still active/unpaused
    W->>MSG: POST /conversations/{id}/messages (client_key=q-{id}, reply_to_seq, metadata)
    W->>DB: TX: complete(lease_token)
```

### 3.2 Run queue state machine

```mermaid
stateDiagram-v2
    [*] --> pending: enqueue_question / enqueue_leader_statement
    pending --> pending: same-sender coalesce (appends msg, extends not_before)
    pending --> done: message.redacted.v1 empties run
    pending --> running: claim_next (not_before <= now, group not busy, fresh lease_token)
    running --> running: lease expired -> reclaimed with new lease_token
    running --> done: complete (fenced by exact lease_token)
    running --> pending: fail & attempts < max_attempts (exponential backoff)
    running --> failed: fail & attempts >= max_attempts
```

---

## 4. Code-reading tour (M1 at `28c9469`)

Follow one student question and one leader correction in order:

1. **Schema & constraints** — [0001_initial.py:22-176](../../migrations/versions/0001_initial.py#L22-L176): inspect `groups.conversation_id` uniqueness, `processed_events(subscription_id, event_id)` PK, `runs` `ck_runs_lease_pair`, partial active-knowledge index `ix_knowledge_active_org_activity`, and `escalations` `uq_escalations_group_kind_msg`.
2. **Auth boundaries** — [core_tokens.py:55-117](../../src/campusly_ai/auth/core_tokens.py#L55-L117) (inbound `EdDSA` verification), [ai_tokens.py:27-64](../../src/campusly_ai/auth/ai_tokens.py#L27-L64) (outbound narrow-scope signing), and [credentials.py:30-63](../../src/campusly_ai/core/credentials.py#L30-L63) (`AgentTokenCache` keyed by `agent_sub`).
3. **F8 durable intake** — [f8_consumer.py:49-314](../../src/campusly_ai/intake/f8_consumer.py#L49-L314), [handler.py:53-177](../../src/campusly_ai/intake/handler.py#L53-L177), and [triggers.py:118-199](../../src/campusly_ai/intake/triggers.py#L118-L199).
4. **Leased queue** — [queue.py:42-292](../../src/campusly_ai/execution/queue.py#L42-L292) and worker dispatch [worker.py:76-136](../../src/campusly_ai/worker.py#L76-L136).
5. **Question execution & grounding** — [question_run.py:83-334](../../src/campusly_ai/agents/question_run.py#L83-L334), [pydantic_ai_gateway.py:41-194](../../src/campusly_ai/agents/pydantic_ai_gateway.py#L41-L194), and [validation.py:28-285](../../src/campusly_ai/agents/validation.py#L28-L285).
6. **Leader learning & cross-group conflicts** — [leader_run.py:68-333](../../src/campusly_ai/agents/leader_run.py#L68-L333) and [store.py:23-362](../../src/campusly_ai/knowledge/store.py#L23-L362).

---

## 5. Hands-on local drills

Run each drill against local PostgreSQL (`make up && make migrate` first):

1. **Drill 1 — Stale-lease fencing and coalescing:**
   ```bash
   uv run pytest tests/execution/test_queue.py -v
   ```
   Trace `test_expired_lease_reclaimed_and_stale_complete_fenced`: verify why the first worker's `complete()` affects zero rows after a second worker reclaims with a new `lease_token`.
2. **Drill 2 — Redaction retraction, Core outage nack, and `410 cursor_expired` recovery:**
   ```bash
   uv run pytest tests/intake/test_intake.py -v
   ```
   Inspect how `test_f8_core_outage_nacks_and_retries_without_losing_event` leaves `processed_events` untouched on `CoreUnavailable` and delivers cleanly on the next tick.
3. **Drill 3 — Cross-group conflict propagation and cross-org isolation:**
   ```bash
   uv run pytest tests/agents/test_leader_run.py tests/agents/test_question_run.py tests/agents/test_validation.py -v
   ```
   Verify that an open conflict in group A forces `confirming` in sibling group B (including via `lookup_activity`) while a different org receives public details only.
4. **Drill 4 — Live F8 + DeepSeek V4.1 Flash browser walkthrough:**
   Follow [local-full-stack-setup.md](../guides/local-full-stack-setup.md) to run `campusly-messaging` (Schema v6) + `CAMS` + `campusly-ai-engine` + `cams-h5` and test grounded answers, personal-status privacy, escalation, silent leader learning, and cross-group answers live in the browser.

---

## 6. Supervisor / owner walkthrough Q&A

1. Why does `F8Consumer` ack Messaging immediately after inserting into `runs` rather than holding the F8 lease until the LLM finishes? What happens if the worker crashes after acking Messaging? *(Hint: `runs` is already durable in PostgreSQL.)*
2. Suppose `message.created.v1` and `message.redacted.v1` arrive for the same `message_id`. Why doesn't `processed_events` drop the redaction as a duplicate?
3. Trace what happens if a leader replies `"Yes"` directly (`reply_to_seq`) to an open question vs. posting `"ok"` with no `reply_to_seq`.
4. A prompt-injected student message convinces the LLM to emit `outcome="answer"` citing an invented `knowledge` ID `99999` or another organization's knowledge item. Walk through the exact lines in `validate_answer()` that stop it.
5. Why can `leader_run` reference a sibling group's `org_knowledge` item in `conflicts`, yet cannot `supersede` or `resolve_pending` it?
6. When `lookup_activity("Code Sprint")` finds two published activities — one owned by `org-cess` (same org) and one by `org-debate` (other org) — what differs in the `ActivityLookupResult` returned to the model and the final `metadata` sent to Messaging?
