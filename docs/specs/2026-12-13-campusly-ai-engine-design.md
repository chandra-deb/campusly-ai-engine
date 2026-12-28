# Campusly AI Engine — Product and System Design

**Date:** 13 December 2026
**Status:** Draft for owner review (supersedes PRD v2.0 of 9 December 2026 where they conflict)
**Owner decisions recorded in this document come from the design conversation of 13 December 2026.**
**Companion:** [Core change list](2026-12-13-core-changes.md)

---

## 1. Intent

Campusly helps student organizations run activities. Organizers already spend their day in chat: they coordinate in groups, answer the same student questions repeatedly, hand-type reminders, re-post corrections, chase volunteers and re-type data Campusly already holds (see §15 for real examples).

The AI Engine makes activity management faster and less stressful **without introducing a new UI**. AI agents appear as ordinary participants in the Campusly messaging system, the same way students do. Organizers delegate work by chatting; agents absorb repetitive group work. Universities eventually adopt Campusly because organizations run better on it.

The messaging engine (`campusly-messaging`) was built for this: a principal is a typed `(kind, sub)` pair with `kind ∈ {human, agent, service}`, and agents join conversations, send and read history exactly like humans, under the same membership checks. The AI Engine is therefore **a messaging participant plus an agent runtime**, not a chat product of its own.

### 1.1 Goals

1. An organizer can ask about and act on their activities by messaging their personal assistant.
2. Activity groups get an agent that answers students' factual questions immediately and escalates the rest to the right humans once.
3. Organizations communicate across their groups (e.g. a team drafts a notice for an activity group) with approvals by the destination group's leaders.
4. Organizations are not forced into one way of working: no fixed hierarchy, no fixed agent roles.
5. Every business fact stays authoritative in Core; every conversation stays authoritative in Messaging.
6. The foundation admits personal, group, activity and organization memory later without a rewrite.

### 1.2 Non-goals for the MVP

- Agents auto-replying in a human's DMs on their behalf (needs a delegation contract; deferred).
- Long-term memory extraction, embeddings, vector search, memory frameworks.
- Scheduled/recurring automations, agent-to-agent conversations.
- Volunteer calls, task tracking, post-event flows (stamping sessions, certificate status, correction requests), duplicate/conflict detection — designed in §14, built after the MVP.
- A general workflow builder.
- Activity reports.

### 1.3 Anti-goals (would be a failure even if it "works")

- A noisy bot that makes students mute activity groups.
- An agent that leaks one group's private discussion into another group.
- An agent that tells students something false, or treats remembered text as a current business fact.
- An agent that performs a consequential change no authorized human approved.
- Organizations forced to configure workflows before getting value.
- The AI Engine quietly becoming a second, unauditable database of business state.

---

## 2. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| **A** | Standalone AI Engine as a messaging participant + typed capability API in Core | Touches four repositories at the start; every boundary already decided is respected; per-space isolation enforced by Messaging itself; capability API reusable | **Chosen by owner** |
| B | Agent logic inside Core (FastAPI), messaging used only as transport | Fastest demo; but an agent with Core's database access is the worst prompt-injection blast radius, LLM load shares Core's process, contradicts the separate-runtime decision | Rejected |
| C | Generic workflow/automation engine first, LLM as one step | Maximum flexibility; months of infrastructure before value; pushes configuration onto organizers | Rejected |

---

## 3. Product model

### 3.1 People and organizations

- An **organization** is a set of students and **any number of groups**. There is no fixed hierarchy. Example (CESS): Executive group, Technical team, Coding Competition team, Members group — each optional.
- A student may belong to any subset of an organization's groups. The president is a student too.
- Each group has **one or more leaders**. A leader is the Messaging `manager` role of that conversation.
- **Activity groups**: created per activity. Default leaders are **the activity creator and the president**; either can add more leaders.
- Business powers (create/edit activities, open check-in, …) come from Core. Today only presidents hold them; Core will later let the president grant powers to others (§9.4).

### 3.2 Spaces

A **space** is any Messaging conversation Campusly knows about:

| Space kind | Messaging shape | Members |
|---|---|---|
| `assistant_dm` | Direct conversation `human:<user>` ↔ `agent:<assistant>` | One user and their assistant |
| `org_group` | Group conversation | Any organization members; leaders = managers |
| `activity_group` | Group conversation linked to one activity | Registered students, leaders, the space's agent |

Core owns the registry mapping each conversation to its organization, kind and activity (Core change C2). Messaging stays generic.

### 3.3 Agents

- **One personal assistant per user**, not per organization. MVP: provisioned on demand for any user who holds an organizer power **or leads any group** (leaders need it as their approval inbox). It lives in that user's `assistant_dm` and acts for that user. A user active in several organizations has one assistant; it infers the organization from the request and asks when ambiguous; every tool call names the organization explicitly and Core checks the user's powers there.
- **One agent identity per group space** (e.g. `agent:sp-<space_id>`). Users perceive "the assistant" everywhere; underneath, each space has its own Messaging principal, so Messaging's membership checks stop an agent in one group from reading another group's history. This is the isolation boundary — it is enforced by Messaging, not by prompts.
- **Templates** (assistant, group helper) are starting configurations (tone, tools, defaults), not limits.

### 3.4 Agent modes per group space

Set by the space's leaders:

| Mode | Behavior | Default for |
|---|---|---|
| Off | Silent | — |
| Mention only | Responds only when `@mentioned` | `org_group` |
| Auto-answer | Answers questions it can ground in trusted sources; mentions always work | `activity_group` |
| Draft for leaders | Sends suggested answers to leaders for approval before posting | — |

Owner confirmed these defaults.

### 3.5 Where answers go (owner decision)

**An agent answers in the conversation where it was asked.** Asked in a group → answered in that group. Asked in a DM → answered in that DM. The agent never redirects a conversation to a private channel in the MVP.

Consequence: in a group, the agent answers only what every member of that group may see. A student asking about **their own** status (registered? waitlist position?) has chosen to ask publicly, so the agent may answer. Anything about **another** person, or any restricted data, is declined in place ("I can't share that here; please ask an organizer"), never redirected.

---

## 4. Building blocks: spaces, actions, policies, triggers

Organizations compose their own way of working from four primitives instead of fixed workflows.

| Primitive | Meaning | MVP members |
|---|---|---|
| **Space** | A conversation (§3.2) | `assistant_dm`, `org_group`, `activity_group` |
| **Action** | A typed thing an agent can propose | `post_message(space)`, `create_activity`, `update_activity(fields)`, `publish_activity`, `open_attendance_window`, `close_attendance_window` |
| **Policy** | Who must approve which action | Defaults in §4.2; per-space approval count |
| **Trigger** | What starts an agent run | message in a space (per mode), `@mention`, tap-and-hold request, Core event |

### 4.1 Proposals

Agents never perform a consequential action directly. They emit a **proposal**: an ordered list of typed actions, a revision number and a human-readable preview, delivered as a card. A proposal is executed only after its policy is satisfied. Any edit creates a new revision and voids earlier approvals.

Reads are not proposals; an agent may read whatever the asking context permits.

### 4.2 Default policies (MVP)

| Action | Who may approve | Notes |
|---|---|---|
| `post_message` to space S (from another space or by request) | Any leader of S | If the requester is a leader of S, their own confirmation tap counts |
| Business actions (`create_activity`, `update_activity`, `publish_activity`, attendance windows) | Any user holding the Core power for that action on that resource | Core re-checks the power at execution time |
| Posts generated purely from public Core facts on a Core event (§6.6) | No approval | Allowed because the content is already public |

Per-space override in MVP: the number of leader approvals required for `post_message` to that space (default 1). A richer policy language (custom approver sets, "2 of the Executive group", policies stated in chat and confirmed as a card) is post-MVP but must fit the same proposal/approval model.

### 4.3 Platform guarantees (not configurable by organizations)

1. Content derived from a private space reaches a different audience only after a human approval. Only the exact approved text crosses; the destination agent never gains read access to the source space.
2. An agent never exceeds the powers of the humans it acts for; Core re-validates every business write.
3. Every agent message shows that it is from an agent, which space/organization it speaks for, and who approved it where applicable.
4. An approval binds one proposal revision.
5. Budgets and rate limits apply to all agent activity (per space, per organization, per run).
6. Agents do not react to messages from other agents in the MVP (loop prevention).

---

## 5. MVP scope

The MVP is delivered in two slices. Slice 2 starts only after slice 1 is accepted.

### Slice 1 — the core loop

1. **Assistant DM** for organizers:
   - Ask about their organization's activities (registrations, capacity, waitlist, deadlines, attendance summaries).
   - Create an activity from text, a pasted notice, or a forwarded message → draft card → refine by chat → approve → Core creates it. Missing required fields produce a short clarification or a visibly incomplete draft.
   - Approval inbox: approval cards for proposals the user may approve arrive here.
2. **Activity group helper** in Auto-answer mode:
   - Answers factual questions from trusted sources only (§6.3).
   - Answers questions about the activity even when the student addressed a leader (`@Chandra do we need a laptop?`); stays out of social or person-directed messages ("@Vishnu are you coming?").
   - Escalates what it cannot answer: replies "I've asked the organizers", sends an escalation card to the space's leaders; a leader's answer is posted as a reply and offered as a saved FAQ for this space.
   - Debounces bursts, stays silent if a leader already answered, answers as a reply.
3. **Notices and cross-group posting**: from any space where the requester is a member, "@assistant tell the <activity> group …" → the agent drafts → proposal → destination leaders approve → the destination space's agent posts it with attribution. When the request is made in a group, that group's agent may synthesize the group's recent discussion. When it is made in the assistant DM, the draft uses only what the user wrote in the DM plus Core facts; the assistant never reads other spaces' history.
4. **Org group agents** in Mention-only mode with the same answer/draft abilities.
5. **Saved FAQs per space** (seed of group memory).

### Slice 2 — enrichment

6. **Event-day commands** in the assistant DM: "open check-in", "who's not here?", "nudge the people who haven't checked in" (posted in the activity group, mentioning only those students).
7. **Core-event notices**: attendance window opened/closing, registration closing, venue/time changed — posted automatically by the activity group's agent (toggle per space, default on).
8. **Live cards**: notices and activity cards reference Core objects; the app renders current data, so a venue change updates every copy; each viewer sees their own registration status on an activity card.
9. **Q&A folding**: question/answer pairs are tagged; the app folds them for everyone except the asker after a short time.
10. **Activity essentials**: a pinned card of what matters (task, deadline, links, template), maintained by leaders; the agent suggests pins from leaders' posts and answers from it.
11. **Tap-and-hold "Draft reply"** on any message the user can see, in DMs and groups; the draft returns only to that user, who sends it as themselves.

---

## 6. Behavior details

### 6.1 Triggers and run admission

- Messages arrive through Messaging F8 durable event consumption (owner: F8 is being completed in `campusly-messaging`). The engine needs from F8: one subscription per agent principal covering every conversation that principal is a member of; at-least-once delivery with an acknowledgement cursor; redelivery after a visibility timeout; event ids for deduplication; membership re-checked on replay. The engine stores its own ack state transactionally with its run creation.
- `intake` hides the transport behind one interface. If F8 is unavailable in an environment, the fallback is polling `GET /v1/conversations/{id}/messages?after=<cursor>` per known space with stored cursors; agent logic does not change.
- Space discovery: the engine learns about spaces from the Core event feed (`space.created`, `space.archived`, see C8) and can reconcile with Core's "list spaces" endpoint at startup.
- Core events arrive through a pull feed (Core change C8).
- **History floor:** an agent never reads or sends to the model any message older than the point it joined the space (`agent_joined_seq`, recorded by Core when the agent is added, C2). Activity groups start with the agent, so this mainly protects existing org groups.
- Admission per message, before any LLM call:
  1. Ignore messages from agents and from the space's own agent.
  2. Apply the space mode.
  3. Cheap prefilter (rules + small model allowed) decides "candidate question / mention / request" vs. chatter.
  4. Debounce: wait for a short quiet period from the same sender (configurable, ~5–10 s) and coalesce.
  5. Enforce per-space and per-org rate limits and budgets.
- At most one active run per space; independent spaces run concurrently.

### 6.2 Context assembly

One component assembles context for every run:

1. System instructions for the template and space.
2. Trusted execution context: agent principal, space, organization, activity, the human the run serves (sender or requester), the audience of the space.
3. Tools allowed for that context.
4. A bounded window of recent space messages (fetched from Messaging history), excluding folded personal Q&A.
5. Saved FAQs and (slice 2) essentials for the space.
6. Current proposal state if the run continues one.
7. **Memory slot** — empty in the MVP; the interface exists so memory plugs in later.

Model output and message content are untrusted. Identity, space and organization never come from model output.

### 6.3 Trusted answer sources

In priority order: live Core data via the capability API; essentials (slice 2); saved FAQs of this space; notices previously posted in this space. Facts Core owns (dates, venues, capacity, counts) are always read live, never from FAQs or history.

### 6.4 Audience rule

In a space, the agent may disclose only information every member of that space may see, plus the asker's own status when the asker is the subject. This rule governs tool results too: tools invoked from a group space run with the **space's audience** as the permission context; tools invoked from an assistant DM run with **the user's** permissions.

Core implements the space audience as a dedicated **audience view** (C5): a field allowlist over published activities only — title, description, category, sessions (dates, times, venues), registration open/close, capacity, remaining spots, waitlist enabled and length, team mode and size, stamp-rule descriptions, published notices/essentials — and the asker's own registration, waitlist position and check-in status. Excluded: reviewer emails, questionnaire schemas and answers, other students' data, drafts and internal settings. Activity groups are created when an activity is **published**, so a group never exists for a draft.

### 6.5 Approvals

- **Approvers:**
  - `post_message` to space S: the current managers of S (Messaging M4, read at approval time, never cached across decisions).
  - Business actions: the requester if they hold the power (their own tap approves); otherwise every user who holds the power on that resource (Core `who_can`, C6).
- Approval cards are delivered to each approver's assistant DM (provisioned on demand, C2) and shown in the originating space as a status card.
- **Card state:** Messaging messages are immutable, so proposal and escalation cards carry only the proposal id; the app renders their current state by fetching `GET /ai/proposals/{id}` through Core when the card is visible and on pull-to-refresh. On a terminal transition the agent also posts one short follow-up message ("Approved by Vishnu · posted to Code Sprint"). This live rendering of proposal cards is part of slice 1; live **activity** cards remain slice 2.
- The tap goes **through Core with the user's own session** (Core change C7). Core records an **approval receipt** (user, proposal, revision, content hash, decision) and forwards the decision to the AI Engine.
- **What receipts protect, honestly stated:** Core executes business writes only with a receipt from a user who currently holds the power (MVP threshold for business actions: one such receipt, enforced by Core). So a compromised AI Engine cannot fabricate a business change. `post_message` is sent by the AI Engine itself as an agent principal; its approval count is enforced by the AI Engine, and Core receipts make every post auditable after the fact but cannot block a compromised engine from posting. Containing that risk relies on per-space agent credentials (C3), rate limits and audit.
- When a proposal's policy is satisfied, the engine executes actions in order:
  - Business actions → Core capability API with idempotency key `proposal_id:revision:action_index`; Core checks receipts and the approvers' current powers.
  - `post_message` → sent by the destination space's agent principal with a Messaging idempotency key derived from the proposal.
- The agent never reports success before receiving the canonical receipt (Core) or message id (Messaging).

### 6.6 Core-event notices (slice 2)

Generated only from public activity data; posted by the activity group's agent without approval (guarantee 1 is not involved); each event processed exactly once via the event id as the Messaging idempotency key.

### 6.7 What leaders can do from chat

`@assistant pause for 1 hour`, change mode, answer escalations, save/remove FAQs, (slice 2) pin/unpin essentials. Mode and approval-count changes are restricted to space leaders.

---

## 7. Architecture

```mermaid
flowchart LR
  H5[H5 app] -- user session --> Core
  H5 -- messaging credential --> MSG[Messaging API + edge]
  Core -- provision spaces, roles, agent members --> MSG
  Core -- "Core→AI JWT (aud campusly-ai-v1)" --> AIAPI[AI API]
  MSG -- "F8 durable events (per agent)" --> AIIN[AI intake]
  Core -- "event feed (pull)" --> AIIN
  AIAPI --> AIDB[(AI PostgreSQL)]
  AIIN --> AIDB
  AIDB --> W[AI workers / Pydantic AI]
  W -- "AI→Core JWT (aud campusly-core-ai-tools-v1)" --> Core
  W -- "agent credentials minted by Core" --> MSG
  W --> LLM[LLM provider]
```

### 7.1 Ownership

| Data | Owner |
|---|---|
| Users, organizations, activities, registrations, attendance, stamps, certificates, volunteers, powers, approval receipts, space registry, activity essentials | Core |
| Conversations, membership, leader (manager) roles, messages, ordering, delivery | Messaging |
| Agent placements and modes, runs, proposals and revisions, policy settings, escalations, saved FAQs, consumer cursors, (later) memory | AI Engine |

If something must be tracked as business state, it belongs in Core, not in agent memory.

### 7.2 AI Engine components

| Component | Responsibility |
|---|---|
| `api` | Internal HTTP API called by Core only: proposal decisions, tap-and-hold draft requests and results, space agent settings, health/metrics |
| `intake` | F8 consumers (one subscription per agent principal), Core event-feed poller; dedupe by event id; admission (§6.1); enqueue runs |
| `execution` | PostgreSQL-backed run queue: `SELECT … FOR UPDATE SKIP LOCKED`, short claim transactions, leases with fencing tokens, bounded retries with backoff, crash recovery, per-space serialization. No transaction open during LLM or tool calls |
| `agents` | Pydantic AI agents per template; usage limits per run (wall clock, model requests, tool calls, tokens) |
| `tools` | Typed tools over the Core capability API and Messaging history; trusted context injected by the app, never from model arguments |
| `context` | Context assembly (§6.2) including the empty memory slot |
| `proposals` | Proposal/revision store, policy evaluation, approval state, execution with idempotency |
| `delivery` | Sends messages/cards as the right agent principal with idempotency keys |
| `knowledge` | Saved FAQs and escalations per space |
| `credentials` | Obtains short-lived Messaging credentials for agent principals from Core (C3); signs AI→Core JWTs |

### 7.3 Technology (carried over from PRD v2.0)

Python, FastAPI, Pydantic/Pydantic AI, HTTPX, PostgreSQL, SQLAlchemy 2.x, Alembic, asyncio, PyJWT + cryptography (EdDSA), uv, pytest, Ruff, Pyright, structured logs and basic metrics, Docker Compose. Hosted LLM, provider configurable; deterministic fake model for tests. Versions pinned after compatibility verification.

### 7.4 Authentication and trust

| Direction | Mechanism |
|---|---|
| H5 → Core | Existing Campusly session (unchanged) |
| H5 → Messaging | Messaging credential issued by Core (F7, Core change C1) |
| Core → AI | Ed25519 JWT signed by Core, `aud campusly-ai-v1`, `actor_id`, optional `organization_id` (absent for assistant-DM context), scopes, ≤10 min lifetime |
| AI → Core | Ed25519 JWT signed by the AI Engine's own key, `aud campusly-core-ai-tools-v1`, narrow scopes |
| AI → Messaging | Short-lived `messaging+jwt` for `kind=agent` principals, minted by Core (the Messaging issuer) only for agent subjects in the space registry (C3) |

Acting for a user: reads from an assistant DM carry `actor_id` = the DM's human (verified by Messaging as the sender); Core checks that user's powers and logs the access. Group-space reads carry the space id; Core limits results to the space audience. Writes require Core-recorded approval receipts (§6.5).

Messaging credentials never authorize AI endpoints and vice versa (distinct audiences). Private keys never leave their service; rotation uses `kid`.

### 7.5 Run results for the app

- Assistant and agent replies are Messaging messages, so the app receives them through the existing live edge and history — no separate result channel.
- Tap-and-hold drafts (not posted) are fetched via Core → AI API with polling and bounded backoff.

---

## 8. Required changes outside the AI Engine

### 8.1 Messaging

| ID | Change | Needed by |
|---|---|---|
| M1 | Optional typed content on messages: `content_type ∈ {text, card}`, an allowlisted JSON `payload` (card kind, object references, actions/chips, attribution), and tags (e.g. `qna`, `notice`). `text` stays required as the fallback. Additive within `/v1` per the protocol's extension rule | Slice 1 |
| M2 | `reply_to` (same app, same conversation, validated) | Slice 1 |
| M3 | Mentions (validated targets, including agent principals) | Slice 1 (agent mentions), slice 2 (targeted nudges) |
| M4 | Service-scoped member listing with roles: `GET /v1/conversations/{id}/members` (new scope, e.g. `members:read`) so the AI Engine can resolve a space's leaders at approval time | Slice 1 |
| M5 | F8 durable event consumption and agent client | Done (owner) |

### 8.2 Core

See the [Core change list](2026-12-13-core-changes.md). Summary: messaging integration (F7), space registry, agent credential minting, service authentication, a permission abstraction that checks powers not titles, the capability API, approval receipts and AI proxy endpoints, an event feed, idempotent activity creation, a principal directory, activity essentials.

### 8.3 H5

Card rendering (activity, proposal/approval, notice, escalation, essentials) with text fallback; quick-reply chips; long-press actions (Draft reply, Send to assistant, forward to assistant); agent badge and attribution; Q&A folding; space agent settings for leaders; approval inbox in the assistant DM.

---

## 9. Key flows

### 9.1 Create an activity from the assistant DM

1. Organizer messages their assistant (text, pasted notice, or forwarded message).
2. Run: assistant calls `get_activity_creation_schema`, drafts, calls `validate_activity_draft`.
3. Assistant replies with a draft card (revision r1) and clarification chips if fields are missing.
4. Refinements produce r2, r3, …
5. Approve → Core records receipt → AI executes `create_activity` (+ sessions, stamp rules) with idempotency key → Core creates it, creates the activity group (leaders: creator + president) with its agent member → AI replies with the canonical activity card.

### 9.2 Student question in an activity group

1. Student posts; F8 delivers to the space's agent; admission passes; debounce.
2. Run reads Core facts / FAQs / notices. If answerable → reply (tagged `qna`).
3. If not → reply "I've asked the organizers", escalation card to leaders' assistant DMs.
4. The escalation card has a reply box. A leader typing an answer and tapping **Post** is the approval of that exact text: it goes through Core like any decision (receipt with content hash), and the activity group's agent posts it as a reply attributed "answered by <leader>" → the card then offers "Save as FAQ". Another leader answering first closes the card for the rest.

### 9.3 Cross-group notice

```mermaid
sequenceDiagram
  participant T as Technical team (member)
  participant AT as Agent in Technical team
  participant AI as AI Engine
  participant L as Leaders of Activity group (assistant DMs)
  participant Core
  participant AG as Agent in Activity group
  T->>AT: @assistant tell Code Sprint participants we start 10:30
  AT->>AI: run (reads Technical team context)
  AI-->>T: status card: proposal r1 (notice + update start time)
  AI-->>L: approval cards
  L->>Core: approve (user session)
  Core->>Core: store approval receipts
  Core->>AI: decision (Core→AI JWT)
  AI->>Core: update_activity (receipts checked, powers re-checked)
  AI->>AG: post exact approved text with attribution
```

The Activity group's agent never reads the Technical team's history; only the approved text crosses.

---

## 10. Memory (post-MVP) and what the MVP prepares

Scopes: **personal** (one user), **group** (one space), **activity** (one activity, survives the group), **organization**. Rule: a memory may be used in a conversation only if every member of that conversation may see it; promotion to a wider audience requires a human.

Principles: memory never stores Core-owned facts; every memory records provenance (message ids, author, time); users manage memory in chat ("what do you remember", "forget that"); organization memory survives leadership change, personal memory does not transfer; explicit saving first, automatic extraction only once quality is measurable.

**The activity learning cycle** (post-MVP): during an activity the engine records generalized escalated questions and their answers plus question frequency/timing (no personal identities); at the end, leaders confirm what carries over; when a similar activity is created ("run it again" or a suggested match), the agent briefs the creator in small batches — confirm still-valid answers, resolve conflicts with the new configuration, answer previously unanswered questions, and suggest description improvements. Only confirmed carried answers are used for auto-answering. Metric: escalation rate per activity across repeat runs.

**MVP preparation:** saved FAQs per space (§5 item 5); every run records agent, space, organization, activity and the human served; runs store the Messaging message ids they responded to; context assembly has the memory slot. No vector store or memory framework is chosen.

---

## 11. Reliability, security and privacy

- AI outages never block Campusly or Messaging operations.
- Duplicate events never create duplicate runs, messages or activities (event-id dedupe, idempotency keys).
- Worker crashes never lose accepted runs (leases, recovery); stale workers cannot overwrite results (fencing).
- Unauthorized tool calls fail closed; prompt injection cannot change identity, space, audience or approvals.
- Logs exclude credentials and message content by default; metrics avoid user/conversation id labels.
- Spaces in Auto-answer mode display that an assistant reads and answers there; enabling it is the leaders' choice. Group messages in such spaces are sent to the configured LLM provider; provider choice and data handling are the owner's operational decision.
- Retention: AI-owned data (runs, proposals, FAQs) follows an explicit retention policy; deleting a space disables its agent and stops pending runs from posting.

---

## 12. Observability and evaluation

Operational: queue depth and oldest age, run latency (admission → reply) p50/p95/p99, model and tool time, tokens and estimated cost per org/space, retries and lease recoveries, escalation counts, approvals pending age.

Product: escalation rate per activity, share of questions answered without escalation, leader time-to-answer on escalations, proposals approved without edits, assistant weekly active organizers.

Quality: an evaluation set built from real CESS activity-group histories (owner confirmed these are public and may be used; they exist today as WeChat screenshots and must be transcribed into replayable conversation fixtures as part of AI-05, with student IDs removed), covering laptop/requirements questions, deadline confusion, conflicting organizer statements, broken links near deadlines, stamp/certificate questions, volunteer coordination, task ambiguity, plus unauthorized requests and prompt-injection attempts. Record measured results only.

---

## 13. Delivery milestones (proposed)

| ID | Content |
|---|---|
| AI-00 | Project scaffold (uv, FastAPI, Pydantic AI, Ruff, Pyright, pytest, Compose), fake model, real-model tool-calling check; Core/AI/Messaging auth contracts finalized |
| AI-01 | Persistence, run queue with leases/fencing, F8 intake for one agent principal, send as agent, idempotency |
| AI-02 | Assistant DM read-only answers via capability API |
| AI-03 | Activity group auto-answer, escalation, saved FAQs |
| AI-04 | Proposals and approvals: activity creation, cross-group notices |
| AI-05 | Slice 1 release readiness: isolation, auth, crash and duplicate tests, evaluation run, owner acceptance |
| AI-06+ | Slice 2 items |

Each milestone depends on the matching Core/Messaging/H5 changes; the Core change list orders them.

---

## 14. Designed for after the MVP

- **Volunteer calls** in org groups: card with [I'm available], slots and backups, automatic time/place details to confirmed volunteers, cancellation promotes a backup. Roster stored in Core (owner: Core volunteer data being added).
- **Tasks**: "@assistant ask Salah to take photos" → tracked task with owner and reminder (stored in Core).
- **Post-event phase**: follow-up sessions (stamping, certificate collection), certificate status with one announcement to eligible students, stamp-eligibility answers, private correction requests verified against Core profiles.
- **Organizer coordination**: duplicate-notice detection, conflicting-statement alerts to leaders, urgent issues (e.g. broken submission link near a deadline) prioritized.
- **Attendance and member lists on request** answered privately from Core instead of hand-typed lists.
- **Multi-space posting** in one approval.
- **Policies stated in chat** and confirmed as cards; playbooks (Solo / Committee / Open).
- **Delegated powers** in Core, including grants to a group's leaders so powers follow role changes.
- **DM auto-reply on behalf of a user** (needs a Messaging delegation grant and on-behalf-of attribution).
- **Memory** (§10).

---

## 15. Evidence from real activity groups

Two CESS activity groups (209 and 272 members) and the CESS Members group showed: a laptop question answered after 27 minutes; a 40-minute wait for task requirements; three different deadlines stated by different organizers; a broken submission link reported near the deadline; duplicate "@all" posts by several organizers; a venue change done by recall and re-post; certificate status asked twice weeks apart; "certificates are ready" posted three times; a certificate correction posted publicly with a student ID; an unanswered "when is the next stamping session?"; volunteer recruitment by six "Available" replies; a volunteer asking for time and place after signing up; hand-typed attendance lists with student IDs. Slice 1 and 2 target the first group of problems; §14 targets the rest.

---

## 16. Decisions and open details

### 16.1 Owner decisions

- Approach A.
- Agents are participants in Messaging; the AI Engine does not own conversations.
- One assistant per user for DMs; agents placed per group; no fixed hierarchy; group leaders approve.
- Activity group leaders default to creator + president.
- Answer where asked (§3.5).
- Group agent defaults: Auto-answer in activity groups, Mention only elsewhere.
- DM auto-reply deferred. Reports deferred.
- F8 is complete; Core volunteer data is being added.
- Real CESS group histories may be used for evaluation.

### 16.2 Designer's calls (owner may override)

- One Messaging agent principal per group space for isolation.
- Approval taps go through Core, which stores approval receipts.
- Core mints agent Messaging credentials (single-issuer model preserved).
- Core events delivered by a pull feed, not push.
- MVP policy = defaults + per-space approval count; richer policies later.
- Targeted nudges are group messages mentioning only the affected students.
- Slice split of the MVP.
- One assistant per user (not per org); assistant DM provisioned for anyone holding an organizer power or leading any group.
- Activity groups are created at publication; group agents use a Core audience view (§6.4).
- Agents never read history from before they joined a space.
- DM-originated cross-group notices use only the DM's text and Core facts.
- An escalation answer typed and posted on the card is the approval of that text.
- Business actions need one receipt from a power holder, enforced by Core; `post_message` approval counts are enforced by the AI Engine (§6.5 states the limit).
- Proposal cards render live in slice 1.

### 16.3 Left to the builder

Exact prefilter technique and debounce interval; context window size and token budgets; retry/backoff values; FAQ matching technique (no vector store); card payload schema details within M1; internal module boundaries.
