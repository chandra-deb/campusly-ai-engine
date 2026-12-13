# Activity Group Assistant — Design (AI Engine v1)

**Date:** 13 December 2026
**Status:** Draft for owner review
**Supersedes for v1:** [Campusly AI Engine — Product and System Design](2026-12-13-campusly-ai-engine-design.md) and its [Core change list](2026-12-13-core-changes.md). Those documents stay as the long-range picture; where they conflict with this one, this one wins for v1.

---

## 1. Intent and why

Campusly is the place where student organizations run activities, including group messaging. Every activity has an activity group where registered students and the organizers in charge talk.

The problem worth solving first is **organizer attention**. Students ask questions all the time whose answers are on the activity detail page, were already announced, or are simply not decided yet. This is human nature and design will not change it: students do not read the detail page, and nobody re-reads it after updates. Each such question costs an organizer a notification, a context switch and a reply. In large groups (the real CESS groups had 209 and 272 members) this eats the time organizers need to run the activity. Students also wait: a laptop question took 27 minutes to be answered, task requirements 40 minutes.

The detail page is deliberately **not** the place for everything. It holds pre-activity setup. Later information (certificates, stamping sessions, follow-ups) is often unknown until the activity ends or a teacher decides, and nobody revisits the page for it anyway.

**What v1 does:** an assistant lives in every activity group. When a student asks something, the assistant answers in the group, as a reply, within seconds — from the activity's live data, the detail page, and what the organizers have already said. If the answer is not decided yet, it says so. If it cannot answer, it says it passed the question on and notifies the group's leaders immediately. Every organizer answer becomes knowledge, so the same question is never escalated twice. Organizers also get a one-tap **Draft reply** for questions students send them privately.

**The goal is a smoother experience for both sides:** students get an answer (or an honest "not yet") in seconds without having to read anything; organizers only spend attention on questions that genuinely need a human, and answer each of those once.

---

## 2. Goals, non-goals, anti-goals

### 2.1 Goals

1. Questions answerable from the activity's data or the organizers' earlier statements are answered in the group within seconds, without an organizer being notified.
2. Questions whose answer is "not decided yet" get that answer, and the asker learns when the organizers post the real answer.
3. Questions the assistant cannot answer reach all leaders of that group immediately, once.
4. An organizer's answer, given once in the group, is reused for every later asker.
5. Conflicting organizer statements are caught and sent to the leaders, never guessed at.
6. An organizer can turn a student's private question into a ready-to-send reply with one tap.

### 2.2 Non-goals for v1

- Org groups (non-activity groups), the personal assistant chat, creating or changing activities by chat, notices across groups, approvals, proposals, approval receipts.
- Natural-language-to-structured actions (volunteer calls, venue changes) — planned second.
- Organizer briefing and per-reader catch-up summaries — planned third.
- Suggesting answers while a student is still typing. The assistant acts only on sent messages (typed or voice-transcribed).
- Private notifications to students; "waiting for this" counters. Group visibility already deduplicates questions ("same" replies).
- Q&A folding, live cards, card-type messages.
- Long-term memory across activities, embeddings, vector search. (Knowledge is stored with provenance so the "run it again" learning cycle can be added later.)

### 2.3 Anti-goals (failure even if it "works")

- An assistant that states something false, or presents a guess as fact.
- A noisy assistant: replying to chatter, "same", social messages, or questions a leader already answered.
- One group's messages or knowledge appearing in another group.
- Disclosing anything about a student other than the asker, or any non-public activity data, in a group.
- Organizers having to configure anything before getting value.
- The AI Engine becoming a second, unauditable copy of activity data that Core owns.

---

## 3. Constraints

- **Core** owns users, organizations, activities, registrations, attendance, stamps, certificates. Facts Core owns (dates, times, venues, deadlines, capacity, counts, a student's registration status) are always read live from Core, never stored as knowledge.
- **Messaging** (`campusly-messaging`) owns conversations, membership, leader (`manager`) roles and messages. An AI agent is an ordinary principal (`kind=agent`) subject to the same membership checks as a human.
- **The AI Engine** is a separate service. It never gets Core's database access.
- AI outages never block messaging or Core.
- Model output and message content are untrusted. Identity, group, organization and activity always come from trusted run context, never from the model.
- Messaging's durable event delivery (F8) is still listed as *proposed* in `campusly-messaging/docs/contracts/protocol.md`. The engine must work without it (§7.2).
- Earlier chat and assistant work in Core and H5 (`feature/activity-messaging-m1`, `feature/group-messaging`, `feature/campusly-assistant-*`, `feature/personal-assistant-*`, `feature/ai-integration*`, `feature/ai_qna_evaluation`, H5 `feat/local-activity-messaging-l4`, `feat/president-ai-voice-chat`) is **abandoned** (owner). Nothing is ported from it and there is no chat data to migrate; chat is built on `campusly-messaging`.
- Group messages are in **English** (owner), so rules-first question detection is viable.

---

## 4. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| **A** | Separate AI Engine service; **one assistant identity per activity group** | Messaging membership enforces isolation between groups; later cross-group features build on it. Costs one credential and one event subscription per group (Core mints agent credentials through the same path it uses for students) | **Chosen by owner** |
| B | Separate service; **one shared assistant identity** in every group | Simpler operations. Isolation rests only on our code: a bug or an injected tool argument could read the wrong conversation and Messaging would not stop it | Rejected: cross-group leaks are an anti-goal |
| C | Assistant logic inside Core | An agent with Core's database access is the worst prompt-injection blast radius; LLM load shares Core's process | Rejected (as in the earlier design) |
| D | Assistant logic inside Messaging | Messaging is a generic engine by design | Rejected |

Earlier in the design conversation a different product shape was also weighed: AI suggestions in the composer while a student types. It was dropped because it calls the model before the student finishes and adds per-keystroke cost; acting on sent messages (with mention or detection) gives the same benefit.

---

## 5. Product behavior

### 5.1 Where the assistant is

- Every activity group has its assistant from creation. Activity groups are created when an activity is **published** (never for drafts); leaders are the activity creator and the president by default. *(Carried over from the earlier design; prerequisite, §8.)*
- **Members (designer's call):** students with a `REGISTERED` or `WAITLISTED` registration (waitlisted students have the most questions); not `PENDING_APPROVAL`/`PENDING_PRIORITY`. Cancelled or removed registrations leave the group. Walk-in activities have no registration, so students join the group when they check in.
- **Leaders:** existing leaders can add or remove leaders (carried over). Only a Messaging service principal can change roles, so leader changes go through Core, and **Core's registry is the authoritative list of a group's leaders** (designer's call). The AI Engine and Core read leaders from Core; no Messaging member-listing endpoint is needed.
- **Lifetime (designer's call):** the group stays open after the activity ends, so post-activity questions (certificates, stamping) work; it is archived when the activity is archived or cancelled.
- **Launch (designer's call):** activities already published and not archived get a group when v1 ships.
- The group shows that an assistant reads and answers questions there.
- The assistant's messages carry an agent badge.
- Leaders can turn the assistant off for their group, or pause it ("@assistant pause for 1 hour"). Default: on.

### 5.2 What triggers it

For every new message in the group:

1. **Ignore** messages from any agent, including itself.
2. **Mentioned** (the student @mentions the assistant): always handled.
3. **Not mentioned:** a cheap check decides whether the message is a question about the activity. Rules first (question marks, question words, mention of an organizer plus a question), a small model only when unsure. "@Chandra do we need a laptop?" is a question about the activity; "@Tom are you coming?" is not. "Same", "+1", thanks, and social chatter are never handled.
4. **Leader messages** are also processed for knowledge (§5.4), whether or not they are questions.
5. A short coalescing window (a few seconds) joins a student's question that arrives split across several messages. There is no longer wait before escalating.
6. At most one run per group at a time; groups run concurrently.

### 5.3 How it answers a student's question

Each handled question ends in exactly one outcome:

| Outcome | When | What the group sees | Leaders notified? |
|---|---|---|---|
| **Answer** | Grounded in live Core facts, the detail page, or knowledge | A reply to the question with the answer, citing the source where useful ("from the activity page", "Chandra, 10 Dec") | No |
| **Not decided yet** | Knowledge has the topic marked pending | "Not decided yet — the organizers will post it here." | No |
| **Already passed on** | The same question is already escalated and still open | A reply linking the earlier question: "Already asked above — the organizers have been notified." | No (no second notification) |
| **Organizers confirming** | Sources conflict (§5.5) | "The organizers are confirming this." | Yes, as a conflict |
| **Passed on** | Nothing grounds an answer | "I've passed this to the organizers." | Yes, immediately |
| **Silent** | Not a question for the assistant, or a leader already replied to it | Nothing | No |

Rules:
- **Never invent.** If the sources do not state it, the outcome is *Passed on*, not a plausible answer.
- **Audience rule.** In a group the assistant discloses only what every member may see (the public activity view, §8.2 C5) plus **the asker's own** status (registration, waitlist position, check-in) when the asker asks about themselves. Anything about another student, or non-public data, is declined in place: "I can't share that here — please ask an organizer."
- Answers are short and are posted as replies to the question.

### 5.4 Knowledge: how organizers' words become answers

Knowledge is per activity group, built from:

1. **The detail page and Core data** — read live every run, never copied.
2. **Leader statements in the group** — messages from the group's current leaders. Each is checked for knowledge: an answer to a question, an announcement, or a "not decided yet" ("certificates: waiting on the teacher"). Extracted automatically, no confirmation tap (owner chose automatic over a per-item tap).

Each knowledge item records: topic, statement, status (`answer` or `pending`), source message id, author, time, and which item it supersedes. Rules:
- Knowledge never stores Core-owned facts as truth. If a leader states a Core-owned fact that differs from Core, that is a conflict (§5.5), not knowledge.
- A leader's later statement that explicitly updates an earlier one on the same topic ("deadline moved to Friday") supersedes it.
- A `pending` item becomes `answer` when a leader posts the answer.
- Students' statements never become knowledge.
- Leaders can see and remove knowledge items (§5.7). Removing an item stops it being used immediately.

**Closing the loop.** When a leader posts something that answers an open escalated question or a pending topic, and the leader's message is not itself a reply to that question, the assistant posts one reply to the original question pointing to the leader's message ("Answered by Chandra ↓"). The asker is notified by the reply; anyone who said "same" sees it in the thread. The open escalation closes.

### 5.5 Conflicts

A conflict is:
- two leader statements on the same topic that disagree, where neither clearly updates the other; or
- a leader statement that disagrees with a Core-owned fact ("deadline is Thursday" while the activity says Friday).

On a conflict the assistant does not pick a side. Students asking about that topic get *Organizers confirming*. All leaders get one notification naming the conflicting statements (and for Core facts: "update the activity, or correct your message"). The conflict resolves when a leader posts a statement that settles it, edits the activity in Core so the statements agree, or removes the stale item (§5.7).

### 5.6 Escalation to leaders

- Recipients: **all current leaders** of the group, read at escalation time (owner decision).
- Timing: **immediately** when the outcome is *Passed on* or a conflict is found (owner decision; no 15-minute wait).
- Delivery: a push notification through Core's existing per-user push (`send_push_to_user`, `app/services/webpushr_service.py`) that opens the question in the group (designer's call).
- Students learn about the assistant's reply or an "Answered by" link the same way they learn about any reply to their message: the chat's own reply/mention notification (a chat prerequisite, §8.3, not AI work).
- An escalation closes when a leader replies to the question, when the assistant links a leader's answer to it (§5.4), or when a leader dismisses it in the panel. Closed escalations do not notify again.

### 5.7 Leader panel

In the group's info screen, visible to that group's leaders only (designer's call — leaders need one place to see and correct what the assistant does, and v1 has no personal assistant chat):

- **Open questions:** escalated questions and conflicts, each linking to the message; dismiss.
- **What the assistant knows:** knowledge items with source, author and time; remove.
- **Settings:** on / off, pause.

### 5.8 Draft reply (private questions)

- In a one-to-one conversation, a user who leads at least one activity group long-presses a received message and taps **Draft reply**.
- The assistant writes a reply grounded in the knowledge and public activity view of the activity groups that user leads, picking the activity the question is about (and saying so in the draft when it is ambiguous, or that it couldn't find an answer).
- The draft is returned only to that user, who edits and sends it as themselves. The assistant never joins, reads or posts in one-to-one conversations.
- Input is the message text the user's client sends (optionally the few messages before it). This gives the assistant nothing the user could not already see.

---

## 6. Worked examples

**Answered.** Student: "do we need to bring a laptop?" The detail page says "Bring a laptop with Python 3." The assistant replies to the question: "Yes — bring a laptop with Python 3 installed (from the activity page)." No leader is notified.

**Not decided yet.** A leader earlier posted "Certificate date depends on the teacher, we'll tell you." A student asks "when do we get certificates?" Reply: "Not decided yet — the organizers will post it here." Two weeks later a leader posts "Certificates ready Friday at B201." The assistant replies to the student's question: "Answered by Chandra ↓". The pending item becomes an answer; the next asker gets "Friday at B201 (Chandra, 28 Dec)."

**Passed on.** "Can we submit in Java?" Nothing covers it. Reply: "I've passed this to the organizers." Both leaders get a push. Another student asks the same five minutes later: "Already asked above — the organizers have been notified." Chandra replies "Java is fine" to the first question; the escalation closes; the statement becomes knowledge.

**Conflict.** Leader A posted "submission deadline Thursday 23:59"; the activity says Friday. A student asks about the deadline: "The organizers are confirming this." Leaders get: "Leader A said Thursday; the activity says Friday — update the activity or correct the message."

---

## 7. Architecture

```mermaid
flowchart LR
  H5[H5 app] -- user session --> Core
  H5 -- messaging credential --> MSG[Messaging]
  Core -- "provision activity groups,\nleaders, assistant member" --> MSG
  Core -- "Core→AI JWT: draft reply,\npanel, space registration" --> AIAPI[AI API]
  MSG -- "new messages (F8 or polling)" --> AIIN[AI intake]
  AIAPI --> AIDB[(AI PostgreSQL)]
  AIIN --> AIDB
  AIDB --> W[AI workers]
  W -- "AI→Core JWT: public activity view,\nasker status, notify leaders" --> Core
  W -- "agent credential per group\n(minted by Core)" --> MSG
  W --> LLM[LLM provider]
```

### 7.1 Ownership

| Data | Owner |
|---|---|
| Activities, registrations, attendance, stamps, certificates, users, organizations, activity-group registry | Core |
| Conversations, membership, leader roles, messages | Messaging |
| Assistant settings per group, runs, knowledge items, escalations, conflicts, intake cursors | AI Engine |

### 7.2 AI Engine components

| Component | Responsibility |
|---|---|
| `api` | Internal HTTP API called by Core only: register/archive a group's assistant, draft reply, leader panel reads and actions, health/metrics |
| `intake` | Receives new-message events per assistant identity; one interface with two transports: Messaging F8 durable consumption when available, otherwise polling `GET /v1/conversations/{id}/messages?after=<cursor>` per group with stored cursors. Dedupe by message id; trigger rules (§5.2); enqueue runs |
| `execution` | PostgreSQL-backed run queue (`FOR UPDATE SKIP LOCKED`, leases with fencing, bounded retries, crash recovery, per-group serialization). No transaction open during model or tool calls |
| `agents` | The question run and the leader-statement run; per-run limits (wall clock, model requests, tokens) |
| `tools` | Read-only tools: public activity view and asker status (Core), group history above the history floor (Messaging), knowledge. Group, activity and asker come from run context |
| `knowledge` | Knowledge items, supersession, pending topics, conflicts, escalations |
| `delivery` | Posts replies as the group's assistant with a Messaging idempotency key derived from the triggering message id and outcome |
| `credentials` | Obtains short-lived agent credentials per group from Core; signs AI→Core JWTs |

**Context per question run:** system instructions; trusted run context (group, activity, asker); the live public activity view and the asker's own status; **all** current knowledge items of the group (an activity's knowledge is small, so no retrieval step — designer's call); a bounded window of recent group messages; open escalations (to detect "already passed on").

### 7.3 Technology

Carried over from the earlier design: Python, FastAPI, Pydantic / Pydantic AI, HTTPX, PostgreSQL, SQLAlchemy 2.x, Alembic, asyncio, PyJWT + cryptography (EdDSA), uv, pytest, Ruff, Pyright, structured logs and basic metrics, Docker Compose. Hosted LLM, provider configurable; a deterministic fake model for tests.

### 7.4 Authentication

| Direction | Mechanism |
|---|---|
| H5 → Core | Existing session |
| H5 → Messaging | Messaging credential issued by Core |
| Core → AI | Ed25519 JWT signed by Core, `aud campusly-ai-v1`, `actor_id`, scopes, ≤ 10 min |
| AI → Core | Ed25519 JWT signed by the AI Engine, `aud campusly-core-ai-tools-v1`, narrow scopes |
| AI → Messaging | Short-lived `messaging+jwt` for each group's `kind=agent` principal, minted by Core only for agent subjects in its registry |

Keys come from configuration; `kid` rotation; tokens never logged. Messaging credentials never authorize AI endpoints and vice versa.

---

## 8. Required changes outside the AI Engine

IDs reuse the earlier change lists where the item is the same.

### 8.1 Messaging

| ID | Change |
|---|---|
| M2 | `reply_to` on messages (same app, same conversation, validated) — answers and "answered by" links are replies |
| M3 | Mentions with validated targets, including agent principals — "@assistant" and "@Chandra …" detection |
| F8 | Durable consumption, when ready; polling works until then |

### 8.2 Core

| ID | Change |
|---|---|
| C1 | Messaging integration: credentials for logged-in users; a Core service principal for provisioning |
| C2 | Activity-group registry and provisioning: group created on publish (creator + president as leaders, the group's assistant as member, keyed provisioning); members per §5.1 kept in sync with registrations and walk-in check-ins; leader add/remove goes through Core, which sets the Messaging role and records leaders; registry row with `conversation_id`, `org_id`, `activity_id`, `agent_sub`, `agent_joined_seq`, leaders; archive on activity archive/cancel; backfill for activities published before launch |
| C3 | Mint agent Messaging credentials for agent subjects in the registry |
| C4 | Service authentication both ways (§7.4) |
| C5 | Public activity view for the AI: field allowlist over published activities (title, description, category, sessions with dates/times/venues, registration open/close, capacity, remaining spots, waitlist, team mode and size, stamp-rule descriptions) plus the asker's own registration, waitlist position and check-in. Excludes reviewer emails, questionnaires and answers, other students' data, drafts, internal settings |
| C9 | Notify-leaders endpoint for the AI: given a group and a message reference, push to its current leaders via `send_push_to_user` |
| C10 | Proxy endpoints for H5: Draft reply, leader panel (Core checks the caller is a leader of the group, or leads any activity group for Draft reply, then calls the AI API) |
| C11 | Display names: map Messaging subjects of a group's members and leaders to display names, for "Chandra, 10 Dec", "Answered by Chandra" and conflict notices (designer's call: Core provides it with the public activity view) |

Not needed in v1 (from the earlier list): the permission-service refactor (C6), approval receipts (C7), the full event feed (C8), idempotent activity creation, principal directory, activity essentials.

### 8.3 H5

Prerequisites (chat itself, not AI work): activity group chat; one-to-one conversations (students already ask organizers privately); notifications for replies and mentions. AI-specific: reply and mention rendering; agent badge; "an assistant answers questions here" notice; leader panel (§5.7); long-press **Draft reply** in one-to-one conversations; push deep link into the question. Voice transcription is owned by the owner separately and arrives as text.

---

## 9. Reliability, security, privacy

- Duplicate events never cause duplicate replies (message-id dedupe, idempotency keys). Crashed workers never lose accepted runs; stale workers cannot post (fencing).
- A run whose group is archived, or whose assistant was turned off or paused, posts nothing.
- History floor: an assistant never reads messages older than when it joined (`agent_joined_seq`; activity groups start with it, so this is mainly defense in depth).
- Prompt injection cannot change group, activity, asker, or audience; tools take these only from run context. All tools are read-only except posting a reply in the run's own group and notifying that group's leaders.
- Group messages in activity groups are sent to the configured LLM provider; the group shows that an assistant reads them. Provider choice and data handling are the owner's operational decision.
- Logs exclude credentials and message content by default; metrics carry no user or conversation labels.
- Rate limits and budgets per group and per organization.
- Retention: knowledge, escalations and runs are deleted with the group; a retention period for archived groups is the owner's call (§12).

---

## 10. Evaluation and success measures

**Automated tests (builder):** the engine's behavior is tested with a deterministic fake model — trigger rules, each outcome in §5.3, knowledge supersession, pending → answer, conflicts, escalation once, "already passed on", audience rule, isolation between groups, prompt-injection attempts against run context, duplicates and crash recovery. These test the engine's logic, not answer quality.

**Answer quality (owner):** the owner tests the assistant manually once it is first connected to the UI (owner decision). No transcribed evaluation set is required for v1. The cases above (answerable from the page or a leader's message, pending topics later answered, unanswerable and repeated questions, chatter, person-directed questions, conflicts, questions about another student) are the checklist for that testing. Record measured results only.

**In use:**
- Share of student questions resolved without a leader notification.
- Time from question to first reply.
- Leader notifications per activity (escalations + conflicts).
- Answers a leader later corrected or removed (proxy for wrong answers).
- Draft replies sent vs. discarded.

---

## 11. Owner decisions (this conversation)

- Everything happens inside Campusly, including group messaging.
- Worst problem: students asking what they could have known; it wastes organizer attention. Design around human nature, not against it.
- The detail page is not the place for everything; no one re-reads it.
- Answer in the group, as a reply. No private notifications to students; no "waiting" counters.
- Act on sent messages only (mention or detection), not while typing. Voice transcription is the owner's separate work.
- Trigger: mention, plus questions detected after sending.
- Escalate immediately, to all leaders of the group.
- v1 scope: only the question loop plus Draft reply. Structured actions second, organizer briefing third.
- Approach A: separate service, one assistant identity per activity group.
- Earlier in-Core chat and assistant branches are abandoned.
- Group messages are in English.
- Answer quality is tested manually by the owner once connected to the UI.
- `campusly-ai-engine` is its own git repository; agent instruction files (AGENTS.md, CLAUDE.md and similar) are git-ignored, never committed.

### Designer's calls (owner may override)

- Leader statements become knowledge automatically; conflicts go to leaders.
- Escalations are delivered as push notifications that open the question.
- A leader panel in group info for open questions, knowledge and settings.
- "Already passed on" replies to repeat questions without notifying again.
- One "Answered by" reply links a leader's later answer to the original question.
- All of a group's knowledge goes into each run; no retrieval step.
- Polling transport until F8 is available.
- Group membership, leader authority in Core's registry, group lifetime and launch backfill (§5.1).
- Display names come from Core (C11).
- The implementation plan covers all four repositories in dependency order; each milestone still needs its own authorization, and the AI Engine follows the CAMS engineering rules (`CAMS/AGENTS.md` and its linked constitution).
- Draft reply is offered to users who lead at least one activity group, in one-to-one conversations only.

---

## 12. Left to the builder

Exact question-detection rules and the small model; coalescing window length; recent-message window size; token budgets and rate limits; retry/backoff values; topic matching for knowledge and repeat questions; wording of assistant messages; Draft reply transport (synchronous with timeout, or polling); internal module boundaries; how Core tells the engine about new and archived groups (call on provisioning plus a reconcile listing is acceptable).

Owner calls still open (do not block planning): retention period for archived groups; LLM provider.
