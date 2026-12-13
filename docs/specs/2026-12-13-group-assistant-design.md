# Group Assistant — Design (AI Engine v1)

**Date:** 13 December 2026
**Status:** Draft for owner review
**Supersedes for v1:** [Campusly AI Engine — Product and System Design](2026-12-13-campusly-ai-engine-design.md) and its [Core change list](2026-12-13-core-changes.md). Those documents stay as the long-range picture; where they conflict with this one, this one wins for v1.

---

## 1. Intent and why

Campusly is the place where student organizations run activities, including group messaging. Groups are generic: anyone with a group's invitation link can join, a group's leaders run it, and an organization may use one group for several related activities or a separate group per activity.

The problem worth solving first is **organizer attention**. Students ask questions all the time whose answers are on the activity detail page, were already announced, or are simply not decided yet. This is human nature and design will not change it: students do not read the detail page, and nobody re-reads it after updates. Each such question costs an organizer a notification, a context switch and a reply. In large groups (the real CESS groups had 209 and 272 members) this eats the time organizers need to run the activity. Students also wait: a laptop question took 27 minutes to be answered, task requirements 40 minutes.

The detail page is deliberately **not** the place for everything. It holds pre-activity setup. Later information (certificates, stamping sessions, follow-ups) is often unknown until the activity ends or a teacher decides, and nobody revisits the page for it anyway.

**What v1 does:** every group has an assistant. When a student asks about an activity, the assistant answers in the group, as a reply, within seconds — from live activity data, the detail page, and what the group's leaders have already said. If the answer is not decided yet, it says so. If it cannot answer, it says it passed the question on and notifies the group's leaders immediately. Every leader answer becomes knowledge, so the same question never needs a human twice. Organizers also get a one-tap **Draft reply** for questions students send them privately.

**The goal is a smoother experience for both sides:** students get an answer (or an honest "not yet") in seconds without having to read anything; organizers only spend attention on questions that genuinely need a human, and answer each of those once.

---

## 2. Goals, non-goals, anti-goals

### 2.1 Goals

1. Questions answerable from activity data or the leaders' earlier statements are answered in the group within seconds, without a leader being notified.
2. Questions whose answer is "not decided yet" get that answer, and the asker learns when the leaders post the real answer.
3. Questions the assistant cannot answer reach all leaders of that group immediately, once.
4. A leader's answer, given once in the group, is reused for every later asker.
5. Conflicting leader statements are caught and sent to the leaders, never guessed at.
6. A leader can turn a student's private question into a ready-to-send reply with one tap.

### 2.2 Non-goals for v1

- The personal assistant chat, creating or changing activities by chat, notices across groups, approvals, proposals, approval receipts.
- Natural-language-to-structured actions (volunteer calls, venue changes) — planned second.
- Organizer briefing and per-reader catch-up summaries — planned third.
- Suggesting answers while a student is still typing. The assistant acts only on sent messages (typed or voice-transcribed).
- Private notifications to students; "waiting for this" counters. Group visibility already deduplicates questions ("same" replies).
- Q&A folding, live cards, card-type messages.
- Long-term memory across groups, embeddings, vector search. (Knowledge is stored with provenance so a "run it again" learning cycle can be added later.)

### 2.3 Anti-goals (failure even if it "works")

- An assistant that states something false, or presents a guess as fact.
- A noisy assistant: replying to chatter, "same", social messages, or questions a leader already answered.
- One group's messages or knowledge appearing in another group.
- Disclosing anything about a student other than the asker, or any non-public activity data, in a group.
- Leaders having to configure anything before getting value.
- The AI Engine becoming a second, unauditable copy of activity data that Core owns.

---

## 3. Constraints

- **Core** owns users, organizations, activities, registrations, attendance, stamps, certificates. Facts Core owns (dates, times, venues, deadlines, capacity, counts, a student's registration status) are always read live from Core, never stored as knowledge.
- **Messaging** (`campusly-messaging`) owns conversations, membership, leader (`manager`) roles and messages. An AI agent is an ordinary principal (`kind=agent`) subject to the same membership checks as a human. Only a Messaging service principal can change roles.
- **The AI Engine** is a separate service. It never gets Core's database access.
- AI outages never block messaging or Core.
- Model output and message content are untrusted. Identity, group, activity and asker always come from trusted run context, never from the model.
- Messaging's durable event delivery (F8) is still listed as *proposed* in `campusly-messaging/docs/contracts/protocol.md`. The engine must work without it (§7.2).
- Earlier chat and assistant work in Core and H5 (`feature/activity-messaging-m1`, `feature/group-messaging`, `feature/campusly-assistant-*`, `feature/personal-assistant-*`, `feature/ai-integration*`, `feature/ai_qna_evaluation`, H5 `feat/local-activity-messaging-l4`, `feat/president-ai-voice-chat`) is **abandoned** (owner). Nothing is ported and there is no chat data to migrate; chat is built on `campusly-messaging`.
- Group messages are in **English** (owner), so rules-first question detection is viable.
- The model is reached through an **OpenAI-compatible API** the owner provides (base URL, key and model name are configuration).

---

## 4. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| **A** | Separate AI Engine service; **one assistant identity per group** | Messaging membership enforces isolation between groups; later cross-group features build on it. Costs one credential and one event subscription per group (Core mints agent credentials through the same path it uses for students) | **Chosen by owner** |
| B | Separate service; **one shared assistant identity** in every group | Simpler operations. Isolation rests only on our code: a bug or an injected tool argument could read the wrong conversation and Messaging would not stop it | Rejected: cross-group leaks are an anti-goal |
| C | Assistant logic inside Core | An agent with Core's database access is the worst prompt-injection blast radius; LLM load shares Core's process | Rejected (as in the earlier design) |
| D | Assistant logic inside Messaging | Messaging is a generic engine by design | Rejected |

Earlier in the design conversation a different product shape was also weighed: AI suggestions in the composer while a student types. It was dropped because it calls the model before the student finishes and adds per-keystroke cost; acting on sent messages (with mention or detection) gives the same benefit.

---

## 5. Product behavior

### 5.1 Groups, leaders and activities

- **Groups are generic** (owner). Anyone with the group's invitation link joins; membership is not tied to registrations.
- **A group per activity by default** (owner): creating an activity also creates a group that covers it, unless the creator turns that off at creation. Its leaders are the creator and the organization's president (carried over from the earlier design). Until the activity is published, the assistant has no public details for it and answers only from the group's knowledge (designer's call). Organizations that prefer one group for several activities turn the default off and link the activity to an existing group instead.
- **Leaders** are the group's managers. Existing leaders can add or remove leaders (owner). Because only a Messaging service principal can change roles, leader changes go through Core, and **Core's group registry is the authoritative list of a group's leaders** (designer's call).
- **Lifetime** (owner): a group stays open until its admins delete it. Deleting a group deletes its assistant, knowledge, escalations and runs.
- **Linked activities:** a group covers zero or more activities; an activity may be covered by more than one group. Besides the default group, leaders link and unlink activities in the leader panel (§5.8). **Linking requires the leader to also hold edit rights on that activity in Core** (owner confirmed), so a group cannot present itself as an activity's organizers without the organizers' rights.
- **The assistant:** every group gets its own assistant identity when it is created, on by default. Leaders can turn it off or pause it ("@assistant pause for 1 hour"). The group shows that an assistant reads and answers questions there; its messages carry an agent badge.

### 5.2 What triggers it

For every new message in the group:

1. **Ignore** messages from any agent, including itself.
2. **Mentioned** (the student @mentions the assistant): always handled.
3. **Not mentioned:** a cheap check decides whether the message is a question **about an activity** — a linked activity, a published activity it names, or a topic in the group's knowledge. Rules first (question marks, question words, mention of a leader plus a question, activity names), a small model only when unsure. "@Chandra do we need a laptop?" in a group covering Code Sprint is handled; "@Tom are you coming?" is not. "Same", "+1", thanks, and social chatter are never handled. General questions unrelated to any activity are left to the group's people.
4. **Leader messages** are also processed for knowledge (§5.4), whether or not they are questions.
5. A short coalescing window (a few seconds) joins a question that arrives split across several messages. There is no longer wait before escalating.
6. At most one run per group at a time; groups run concurrently.

### 5.3 Which activity a question is about

- If the group covers one activity and the question doesn't name another, it is about that one.
- If the group covers several, the assistant infers the activity from the question and recent messages; if it can't tell, it asks the student which one (naming the candidates).
- If the question names a published activity the group does not cover (students may ask about other activities), it is answered from that activity's **public details only** (§5.5).

### 5.4 Knowledge: how leaders' words become answers

Knowledge is per group, built from:

1. **The detail page and Core data** of the relevant activity — read live every run, never copied.
2. **Leader statements in the group** — messages from the group's current leaders. Each is checked for knowledge: an answer to a question, an announcement, or a "not decided yet" ("certificates: waiting on the teacher"). Extracted automatically, no confirmation tap (owner).

Each knowledge item records: topic, the activity it concerns (or none, for group-wide items), statement, status (`answer` or `pending`), source message id, author, time, and which item it supersedes. Rules:
- Knowledge never stores Core-owned facts as truth. If a leader states a Core-owned fact that differs from Core, that is a conflict (§5.6), not knowledge.
- A leader's later statement that explicitly updates an earlier one on the same topic ("deadline moved to Friday") supersedes it.
- A `pending` item becomes `answer` when a leader posts the answer.
- Students' statements never become knowledge.
- **A group's knowledge is used only in that group.** A question in group X about an activity that group Y also covers never uses group Y's knowledge.
- Leaders can see and remove knowledge items (§5.7). Removing an item stops it being used immediately.

**Closing the loop.** When a leader posts something that answers an open escalated question or a pending topic, and the leader's message is not itself a reply to that question, the assistant posts one reply to the original question pointing to the leader's message ("Answered by Chandra ↓"). The asker is notified by the chat's normal reply notification; anyone who said "same" sees it in the thread. The open escalation closes.

### 5.5 How it answers

Each handled question ends in exactly one outcome:

| Outcome | When | What the group sees | Leaders notified? |
|---|---|---|---|
| **Answer** | Grounded in live Core facts, the detail page, or this group's knowledge | A reply with the answer, citing the source where useful ("from the activity page", "Chandra, 10 Dec") | No |
| **Not decided yet** | This group's knowledge has the topic marked pending | "Not decided yet — the organizers will post it here." | No |
| **Already with the organizers** | The same question is already escalated and still open | A friendly reply as if answering for the first time: "The organizers have this question and will answer here." (owner: answer nicely again, no "asked above" pointer) | No — the open escalation already covers it (designer's call) |
| **Organizers confirming** | Sources conflict (§5.6) | "The organizers are confirming this." | Yes, as a conflict |
| **Public details only** | The question is about an activity this group does not cover, and its public details don't answer it | The public facts it does have, and "for more, ask that activity's organizers" | No — this group's leaders may not run that activity |
| **Passed on** | About a covered activity (or the assistant was mentioned), and nothing grounds an answer | "I've passed this to the organizers." | Yes, immediately |
| **Silent** | Not a question about an activity, or a leader already replied to it | Nothing | No |

Rules:
- **Never invent.** If the sources do not state it, the outcome is *Passed on* (or *Public details only*), not a plausible answer.
- **Repeat questions are answered again**, nicely, every time, as if for the first time (owner).
- **Audience rule.** Anyone with the link can be in a group, so in a group the assistant discloses only an activity's public details and the group's own knowledge, plus **the asker's own** status (registration, waitlist position, check-in) when the asker asks about themselves. Anything about another student, or non-public data, is declined in place: "I can't share that here — please ask an organizer."
- It never reveals other groups or their content.
- Answers are short and are posted as replies to the question.

### 5.6 Conflicts

A conflict is:
- two leader statements in the group on the same topic that disagree, where neither clearly updates the other; or
- a leader statement that disagrees with a Core-owned fact of a covered activity ("deadline is Thursday" while the activity says Friday).

On a conflict the assistant does not pick a side. Students asking about that topic get *Organizers confirming*. All leaders get one notification naming the conflicting statements (for Core facts: "update the activity, or correct your message"). The conflict resolves when a leader posts a statement that settles it, edits the activity in Core so the statements agree, or removes the stale item (§5.7).

### 5.7 Escalation to leaders

- Recipients: **all current leaders** of the group (owner).
- Timing: **immediately** when the outcome is *Passed on* or a conflict is found (owner).
- Delivery: a push notification through Core's existing per-user push (`send_push_to_user`, `CAMS/app/services/webpushr_service.py`) that opens the question in the group (designer's call).
- An escalation closes when a leader replies to the question, when the assistant links a leader's answer to it (§5.4), or when a leader dismisses it in the panel. Closed escalations do not notify again.

### 5.8 Leader panel

In the group's info screen, visible to that group's leaders only (owner confirmed):

- **Open questions:** escalated questions and conflicts, each linking to the message; dismiss.
- **What the assistant knows:** knowledge items with source, author and time; remove.
- **Activities this group covers:** link / unlink (rule in §5.1).
- **Settings:** on / off, pause.

### 5.9 Draft reply (private questions)

- In a one-to-one conversation, a user who leads at least one group long-presses a received message and taps **Draft reply**.
- The assistant writes a reply grounded in the public details of the relevant activity and the knowledge of the groups that user leads, picking the activity the question is about (and saying so in the draft when it is ambiguous, or that it couldn't find an answer).
- The draft is returned only to that user, who edits and sends it as themselves. The assistant never joins, reads or posts in one-to-one conversations.
- Input is the message text the user's client sends (optionally the few messages before it). This gives the assistant nothing the user could not already see.

### 5.10 Names

The assistant refers to people by their Campusly user name (`users.name` in Core) — "Chandra, 10 Dec", "Answered by Chandra". Nothing more (owner).

---

## 6. Worked examples

**Answered.** A group covers Code Sprint. Student: "do we need to bring a laptop?" The detail page says "Bring a laptop with Python 3." Reply: "Yes — bring a laptop with Python 3 installed (from the activity page)." No leader is notified.

**Not decided yet.** A leader earlier posted "Certificate date depends on the teacher, we'll tell you." A student asks "when do we get certificates?" Reply: "Not decided yet — the organizers will post it here." Two weeks later a leader posts "Certificates ready Friday at B201." The assistant replies to the student's question: "Answered by Chandra ↓". The next asker gets "Friday at B201 (Chandra, 28 Dec)."

**Passed on, then asked again.** "Can we submit in Java?" Nothing covers it. Reply: "I've passed this to the organizers." Both leaders get a push. Another student asks the same five minutes later: "Good question — the organizers have it and will answer here." No second push. Chandra replies "Java is fine" to the first question; the escalation closes; the statement becomes knowledge.

**Another activity.** The group covers Code Sprint. A student asks "when does registration for the Debate Cup close?" Debate Cup is published but not covered by this group. Reply from its public details: "Registration for Debate Cup closes 20 Dec, 23:59. For anything else, ask its organizers."

**Several activities.** A group covers Code Sprint and Code Sprint Finals. "What's the venue?" — the recent messages are about the finals, so it answers for the finals; if it can't tell, it asks "Code Sprint or Code Sprint Finals?"

**Conflict.** Leader A posted "submission deadline Thursday 23:59"; the activity says Friday. A student asks about the deadline: "The organizers are confirming this." Leaders get: "Leader A said Thursday; the activity says Friday — update the activity or correct the message."

---

## 7. Architecture

```mermaid
flowchart LR
  H5[H5 app] -- user session --> Core
  H5 -- messaging credential --> MSG[Messaging]
  Core -- "provision groups, leaders,\nassistant member" --> MSG
  Core -- "Core→AI JWT: draft reply,\npanel, group registration" --> AIAPI[AI API]
  MSG -- "new messages (F8 or polling)" --> AIIN[AI intake]
  AIAPI --> AIDB[(AI PostgreSQL)]
  AIIN --> AIDB
  AIDB --> W[AI workers]
  W -- "AI→Core JWT: public activity view,\nasker status, notify leaders, names" --> Core
  W -- "agent credential per group\n(minted by Core)" --> MSG
  W --> LLM[OpenAI-compatible API]
```

### 7.1 Ownership

| Data | Owner |
|---|---|
| Activities, registrations, attendance, stamps, certificates, users and names, organizations; group registry (conversation, assistant identity, leaders, linked activities) | Core |
| Conversations, membership, leader roles, messages | Messaging |
| Assistant settings per group, runs, knowledge items, escalations, conflicts, intake cursors | AI Engine |

### 7.2 AI Engine components

| Component | Responsibility |
|---|---|
| `api` | Internal HTTP API called by Core only: register/delete a group's assistant, linked-activity changes, draft reply, leader panel reads and actions, health/metrics |
| `intake` | Receives new-message events per assistant identity; one interface with two transports: Messaging F8 durable consumption when available, otherwise polling `GET /v1/conversations/{id}/messages?after=<cursor>` per group with stored cursors. Dedupe by message id; trigger rules (§5.2); enqueue runs |
| `execution` | PostgreSQL-backed run queue (`FOR UPDATE SKIP LOCKED`, leases with fencing, bounded retries, crash recovery, per-group serialization). No transaction open during model or tool calls |
| `agents` | The question run and the leader-statement run; per-run limits (wall clock, model requests, tokens) |
| `tools` | Read-only tools: public activity view, activity lookup by name and asker status (Core); group history above the history floor (Messaging); this group's knowledge. Group, covered activities and asker come from run context |
| `knowledge` | Knowledge items, supersession, pending topics, conflicts, escalations |
| `delivery` | Posts replies as the group's assistant with a Messaging idempotency key derived from the triggering message id and outcome |
| `credentials` | Obtains short-lived agent credentials per group from Core; signs AI→Core JWTs |

**Context per question run:** system instructions; trusted run context (group, covered activities, asker); live public details of the relevant activity and the asker's own status; **all** current knowledge items of the group (small, so no retrieval step — designer's call); a bounded window of recent group messages; open escalations.

### 7.3 Technology

Carried over from the earlier design: Python, FastAPI, Pydantic / Pydantic AI, HTTPX, PostgreSQL, SQLAlchemy 2.x, Alembic, asyncio, PyJWT + cryptography (EdDSA), uv, pytest, Ruff, Pyright, structured logs and basic metrics, Docker Compose. The model is called through the owner's **OpenAI-compatible API** (base URL, key, model names from configuration; a cheaper model may be configured for question detection). A deterministic fake model for tests.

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
| C2 | Group registry: `conversation_id`, `agent_sub`, `agent_joined_seq`, leaders, linked activities. Activity creation creates a linked group by default (creator + president as leaders; a "create group" option the creator can turn off; keyed provisioning so retries are safe). On any group creation, add the group's assistant as a member and register it with the AI Engine. Leader add/remove goes through Core (sets the Messaging role, records the leader). Link/unlink activities (caller must be a group leader **and** hold edit rights on the activity). Group deletion removes the assistant and tells the AI Engine |
| C3 | Mint agent Messaging credentials for agent subjects in the registry |
| C4 | Service authentication both ways (§7.4) |
| C5 | Public activity view for the AI: field allowlist over **published** activities (title, description, category, sessions with dates/times/venues, registration open/close, capacity, remaining spots, waitlist, team mode and size, stamp-rule descriptions); lookup of published activities by name; plus the asker's own registration, waitlist position and check-in. Excludes reviewer emails, questionnaires and answers, other students' data, drafts, internal settings |
| C9 | Notify-leaders endpoint for the AI: given a group and a message reference, push to its current leaders via `send_push_to_user` |
| C10 | Proxy endpoints for H5: Draft reply, leader panel (Core checks the caller is a leader of the group, or leads any group for Draft reply, then calls the AI API) |
| C11 | User names: map Messaging subjects to `users.name` |

Not needed in v1 (from the earlier list): the permission-service refactor (C6), approval receipts (C7), the full event feed (C8), idempotent activity creation, principal directory, activity essentials.

### 8.3 H5

Prerequisites (chat itself, not AI work, owner confirmed): generic groups with invitation links, leaders and deletion; a "create group" option (on by default) in activity creation; one-to-one conversations; notifications for replies and mentions. AI-specific: reply and mention rendering; agent badge; "an assistant answers questions here" notice; leader panel (§5.8) including linked activities; long-press **Draft reply** in one-to-one conversations; push deep link into the question. Voice transcription is the owner's separate work and arrives as text.

---

## 9. Reliability, security, privacy

- Duplicate events never cause duplicate replies (message-id dedupe, idempotency keys). Crashed workers never lose accepted runs; stale workers cannot post (fencing).
- A run whose group was deleted, or whose assistant was turned off or paused, posts nothing.
- History floor: an assistant never reads messages older than when it joined (`agent_joined_seq`; groups start with it, so this is mainly defense in depth).
- Prompt injection cannot change group, covered activities, asker, or audience; tools take these only from run context. All tools are read-only except posting a reply in the run's own group and notifying that group's leaders.
- Group messages are sent to the configured model API; the group shows that an assistant reads them. Data handling of that API is the owner's operational decision.
- Logs exclude credentials and message content by default; metrics carry no user or conversation labels.
- Rate limits and budgets per group.

---

## 10. Testing and success measures

**Automated tests (builder):** the engine's behavior is tested with a deterministic fake model — trigger rules, activity resolution (one, several, uncovered), each outcome in §5.5, knowledge supersession, pending → answer, conflicts, escalation once, repeat questions answered again without a second push, the audience rule, isolation between groups (including two groups covering the same activity), prompt-injection attempts against run context, duplicates and crash recovery. These test the engine's logic, not answer quality.

**Answer quality (owner):** the owner tests the assistant manually once it is first connected to the UI (owner). The worked examples in §6 and the outcomes in §5.5 are the checklist. Record measured results only.

**In use:**
- Share of student questions resolved without a leader notification.
- Time from question to first reply.
- Leader notifications per group (escalations + conflicts).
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
- Approach A: separate service, one assistant identity per group.
- Earlier in-Core chat and assistant branches are abandoned. Group messages are in English. Answer quality is tested manually by the owner once connected to the UI.
- Groups are generic: invitation-link membership, not one per activity; a group may serve several activities; students may ask about other activities.
- Creating an activity creates a group for it by default; the creator can turn that off.
- Leaders can add/remove leaders. Groups stay open until their admins delete them.
- Runs, knowledge and escalation history are kept while the group exists.
- Leader statements become knowledge automatically. Leader panel as described.
- Repeat questions are answered again, nicely.
- Names are just the user name.
- Chat prerequisites (one-to-one chats, reply/mention notifications) belong to the chat work.
- The model is called through the owner's OpenAI-compatible API.
- The plan covers all four repositories in dependency order; each milestone still needs its own authorization.
- `campusly-ai-engine` is its own git repository; agent instruction files (AGENTS.md, CLAUDE.md and similar) are git-ignored, never committed.

### Designer's calls (owner may override)

- Core's group registry is the authoritative list of leaders; leader changes go through Core.
- Owner confirmed: linking requires group leadership **and** edit rights on the activity; every group gets an assistant on creation, on by default, handling only questions about activities and the group's knowledge; a repeat of an open escalated question gets a friendly reply but no second push; Draft reply is offered to anyone who leads at least one group.
- Before publication, the assistant answers about the activity only from the group's knowledge.
- Questions about activities a group doesn't cover are answered from public details only, never escalated to this group's leaders, and never use another group's knowledge.
- Escalations are delivered as push notifications that open the question.
- One "Answered by" reply links a leader's later answer to the original question.
- All of a group's knowledge goes into each run; no retrieval step.
- Polling transport until F8 is available.
- Draft reply is offered in one-to-one conversations only.
- The AI Engine follows the CAMS engineering rules (`CAMS/AGENTS.md` and its linked constitution).

---

## 12. Left to the builder

Exact question-detection rules and the small model; coalescing window length; recent-message window size; token budgets and rate limits; retry/backoff values; topic matching for knowledge and repeat questions; activity-name matching; wording of assistant messages; Draft reply transport (synchronous with timeout, or polling); internal module boundaries; how Core tells the engine about new and deleted groups (call on provisioning plus a reconcile listing is acceptable).

No owner calls remain open.
