# Reading the field guide

This guide is the entry point to the story-driven engineering chapters for `campusly-ai-engine`. Each chapter follows the same shape: concrete failure traps, the boundary that stops each trap, exact invariants, verified `file:line` code tours, Mermaid diagrams, hands-on local fault drills, and teach-back walkthrough questions. Read the chapter that matches the milestone you are reviewing; earlier chapters are prerequisites for later ones.

## Chapter Index

- **Chapter 1: Five Ways a Naive AI Bot Breaks a Group Chat — F8 Intake, Leased Queues & Deterministic Grounding** — [01-f8-intake-queue-and-grounding.md](01-f8-intake-queue-and-grounding.md)

## How to use this guide

1. Read the chapter once for the failure story and the architectural boundary.
2. Re-read the invariant table and Mermaid diagrams with the cited `src/campusly_ai/` files open.
3. Run at least one local drill against the local PostgreSQL + `pytest` or live F8 stack.
4. Answer the teach-back questions aloud before owner acceptance.
5. Keep three statuses separate: **verified locally**, **owner accepted**, and **deployed**. A green `make verify` is not owner acceptance.

The chapters are teaching material, not a substitute for the evidence files. Every `file:line` citation is checked against the revision named in the chapter header.

## Milestone progression

| Milestone | Chapter | What it established | Verification record | Status |
| --- | --- | --- | --- | --- |
| **M0** | — | Aligned group-assistant design spec, implementation plan, and `/ai-tools/v1/*` contract to frozen Messaging Schema v6 (F8) and `cams-h5` metadata v1 (`e624a18`) | [core-ai-tools.md](../contracts/core-ai-tools.md), [engine-api.md](../contracts/engine-api.md) | Locally verified at `e624a18` |
| **M1** | 1 | Standalone Python AI Engine on PostgreSQL 15 + Alembic (`0001_initial`): multi-room `agent_sub` F8 durable consumer + poller fallback, transactional `(subscription_id, event_id)` deduplication, leased/fenced `runs` queue with smart coalescing and per-group serialization, dual Ed25519 JWT auth, chatter-first triggers, Pydantic AI OpenCode Go (`deepseek-v4.1-flash`) gateway, deterministic `validate_answer`/`validate_knowledge`/`build_message_metadata`, silent leader learning, org-scoped cross-group knowledge sharing & conflict propagation, seeded `demo-core`, and `cams-h5` live metadata/`@assistant` wiring | [M1.md](../engineering/evidence/M1.md), [check-28c9469.txt](../engineering/evidence/check-28c9469.txt), [verify-28c9469.txt](../engineering/evidence/verify-28c9469.txt); code/test revision `28c9469` on `grp-ai-engine` | **VERIFIED locally at `28c9469`** — **OWNER ACCEPTANCE REQUIRED**; teach-back separate |
| **M2** | *(planned)* | Leader knowledge read/CRUD & inline Undo APIs, open-question dismiss, 1-tap conflict resolution, group settings endpoints, and leader-only `Remembered · Undo` in `cams-h5` | [roadmap.md](../engineering/roadmap.md) | **PROPOSED** (awaiting owner authorization) |
| **M3** | *(planned)* | Real `CAMS` Core integration (`mint_agent_token`, group registry + linked activities, `/ai-tools/v1/*`, Webpushr push) and H5 Group Info → Assistant tab | [roadmap.md](../engineering/roadmap.md) | **PROPOSED** (separate cross-repo authorization) |
| **M4** | *(planned)* | Private DM `Draft reply`, activity-edit conflict re-check, `processed_events`/`runs` retention sweeps, and live F8 `410 cursor_expired` E2E | [roadmap.md](../engineering/roadmap.md) | **PROPOSED** (separate authorization) |

## M1 glossary

| Term | Concrete meaning here |
| --- | --- |
| Multi-room `agent` principal | One Messaging `agent:<agent_sub>` identity (e.g. `agent:org-cess-assistant`) joined to multiple groups of an organization and served by a single Schema v6 `scope_kind = "member"` subscription. |
| `AgentTokenCache` | Per-`agent_sub` async token cache with per-subject locks, proactive 60-second pre-expiry renewal, and explicit invalidation ([credentials.py:30-63](../../src/campusly_ai/core/credentials.py#L30-L63)). |
| Sub-second F8 ack | `F8Consumer` records `(subscription_id, event_id)` deduplication and enqueues local `runs` in one short PostgreSQL transaction, then immediately acknowledges Messaging so F8 leases never span LLM latency. |
| `processed_events` | Composite primary key `(subscription_id, event_id)` table guaranteeing at-least-once F8 redeliveries never duplicate runs or mutations; distinct from `message_id` because `message.created.v1` and `message.redacted.v1` share a `message_id`. |
| Leased/fenced `runs` queue | PostgreSQL `runs` table claimed via `FOR UPDATE SKIP LOCKED`, serialized to at most one active `running` lease per `group_id`, and fenced on `complete`/`fail` by exact UUID `lease_token`. |
| Smart coalescing | Per-`(group_id, sender)` pending question merging: complete questions (`?` + `>= 4` words) or `@assistant` mentions wait `0.8s`; short fragments wait `4.0s` to combine rapid bursts. |
| Chatter-first trigger filter | Pure-Python classifier (`intake/triggers.py`) that drops tombstones, agent echoes, social chatter (`ok`, `same`, `+1`, emoji), and peer-directed `@mentions` before touching the LLM — while preserving leader direct replies (`reply_to_seq`) to open escalations. |
| Deterministic grounding gate | `validate_answer()` and `validate_knowledge()` — pure Python post-processors that verify every citation against trusted context, enforce fixed privacy copy, force `confirming` on conflicted items, and downgrade ungrounded replies to `passed-on` or `public-only`. |
| `ActivityLookupResult` | Structured tool result from `lookup_activity(name)` pairing a published `PublicActivity` with read-only `same_org_knowledge` and `open_conflicts` **strictly** when `activity.org_id == group.org_id`. |
| Org-scoped conflict propagation | `open_org_conflicts_touching()` queries open `conflict` escalations across all groups in `org_id` overlapping referenced `knowledge_item_ids`, ensuring a conflict raised in sibling group B blocks stale truth in group A too. |
| Metadata v1 (`cams-h5`) | Bounded JSON object (`v: 1`, `outcome`, `headline`, `body`, `sources`, `suggestions`, optional `topic`/`activityId`) validated against Messaging Schema v6 limits (`<= 4096` UTF-8 bytes, depth `<= 6`, `<= 64` keys, `<= 128` nodes, strict safe integers, no floats) alongside the plain `text` fallback. |
| `demo-core` | Local FastAPI stub (`python -m campusly_ai demo-core`) serving the exact `/ai-tools/v1/*` contract with seeded Campusly demo activities for manual UI testing before M3 wires real `CAMS`. |

## M1 teach-back teaser

Chapter 1 follows a twenty-second LLM call that could expire a Messaging lease, a recalled leader message racing a pending run, a slow worker whose lease was reclaimed, a hallucinated citation from a prompt-injected student message, and a contradiction raised in a sibling organization group. Before reading it, try answering these aloud:

1. Why does `F8Consumer` acknowledge Messaging right after enqueuing a `runs` row instead of holding the F8 lease until DeepSeek replies?
2. Why is `processed_events` keyed by `(subscription_id, event_id)` instead of `message_id`?
3. Two rapid messages arrive from the same student (`"Quick question"` then `"do we need a laptop?"`), while a second student asks something else in the same group. How many `runs` rows exist, what coalescing windows apply, and how many runs execute simultaneously in that group?
4. Worker A's lease expires during a network stall and Worker B reclaims the run and finishes it. Worker A wakes up and calls `complete()`. Why does Worker A fail to overwrite Worker B's state, and what prevents two replies from appearing in chat if Worker A had already called Messaging `POST /messages`?
5. Why does `validate_answer()` reject an `ANSWER` whose `activity` or `knowledge` source is missing from trusted context, and what happens instead when the activity belongs to another organization?
6. A leader in `CESS Members` posts a fact that contradicts an active knowledge item learned earlier in `Code Sprint 2026` (same org). Can `CESS Members` `supersede` `Code Sprint 2026`'s item? What happens when a student asks about that topic in *either* group?
7. What happens when `F8Consumer` receives `410 cursor_expired` from Messaging, and why does it never silently drop the gap?

[Read Chapter 1: Five Ways a Naive AI Bot Breaks a Group Chat →](01-f8-intake-queue-and-grounding.md) · [Read the companion essay: Why LLM output is untrusted input →](../blogs/llm-output-is-untrusted.md)
