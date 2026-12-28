# Group Assistant — Design (AI Engine v1)

**Date:** 13 December 2026 (revised 22 December 2026 — frozen Schema v6 F8 contract)
**Status:** Active design (aligned to frozen Messaging Schema v6 / F8 contract)
**Supersedes for v1:** [Campusly AI Engine — Product and System Design](2026-12-13-campusly-ai-engine-design.md) and its [Core change list](2026-12-13-core-changes.md). Those documents stay as the long-range picture; where they conflict with this one, this one wins for v1.

---

## 1. Intent and why

Campusly is the place where student organizations run activities, including group messaging. Groups are generic: anyone with a group's invitation link can join, a group's leaders run it, and an organization may use one group for several related activities or a separate group per activity.

The problem worth solving first is **organizer attention**. Students ask questions all the time whose answers are on the activity detail page, were already announced, or are simply not decided yet. This is human nature and design will not change it: students do not read the detail page, and nobody re-reads it after updates. Each such question costs an organizer a notification, a context switch and a reply. In large groups (the real CESS groups had 209 and 272 members) this eats the time organizers need to run the activity. Students also wait: a laptop question took 27 minutes to be answered, task requirements 40 minutes.

The detail page is deliberately **not** the place for everything. It holds pre-activity setup. Later information (certificates, stamping sessions, follow-ups) is often unknown until the activity ends or a teacher decides, and nobody revisits the page for it anyway.

**What v1 does:** every group has an assistant (defaulting to **Auto-answer** for activity groups and **Mention-only** for general/social groups). When a student asks about an activity, the assistant answers in the group, as a reply, within seconds — from live activity data, the detail page, and what leaders across that organization's groups have already said about that activity. If the student asks about their own registration or check-in status, the assistant points them to the group's top activity bar so personal status stays private and off the group feed. If the answer is not decided yet, it says so. If it cannot answer, it says it passed the question on and notifies the group's leaders immediately. Every leader answer becomes knowledge automatically (with a subtle leader-only **Undo** right on the message in chat), so the same question never needs a human twice. Organizers also get one-tap **Draft reply** for questions students send them privately.

**The goal is a smoother experience for both sides:** students get an answer (or an honest "not yet") in seconds without having to read anything; organizers only spend attention on questions that genuinely need a human, and answer each of those once.

---

## 2. Goals, non-goals, anti-goals

### 2.1 Goals

1. Questions answerable from activity data or leaders' earlier statements (including matching activity knowledge from other groups of the same organization) are answered in the group within seconds, without a leader being notified.
2. Questions whose answer is "not decided yet" get that honest answer; once a leader posts the real answer in the group, knowledge updates automatically so later askers get it (normal messaging notifications handle message delivery — no extra closed-loop bot reply).
3. Questions the assistant cannot answer reach all leaders of that group immediately, once.
4. A leader's answer, given once in the group, is remembered automatically (with a leader-only inline **Undo** in chat) and reused for every later asker.
5. Conflicting leader statements (or Core-fact mismatches) are caught, surfaced separately from clean knowledge, and resolvable in one tap.
6. A leader can turn a student's private question into a ready-to-send reply with one tap (and optionally save a manual DM answer into a led group's knowledge).

### 2.2 Non-goals for v1

- The personal assistant chat, creating or changing activities by chat, notices across groups, approvals, proposals, approval receipts.
- Natural-language-to-structured actions (volunteer calls, venue changes) — planned second.
- Organizer briefing and per-reader catch-up summaries — planned third.
- Suggesting answers while a student is still typing. The assistant acts only on sent messages (typed or voice-transcribed).
- Closed-loop `"Answered by ..."` bot replies — dropped as unnecessary noise; Messaging handles ordinary message/reply/mention notifications.
- Typing indicators and LLM response streaming — unnecessary for short grounded answers.
- Automatic scope classification (`group_rule` vs `individual_exception`) during leader knowledge extraction — auto-save plus a leader-only inline **Undo** is simpler and sufficient.
- Escalation routing tiers, delays, or leader claim flows — keep immediate notification to all group leaders as-is for v1.
- Private notifications to students; "waiting for this" counters.
- Q&A folding, live cards, interactive card-type messages. (Messaging carries only an optional JSON `metadata` field so H5 can render structured outcomes and source citations, with `text` as the plain fallback.)
- Long-term memory across organizations, embeddings, vector search. (Knowledge is stored with provenance so a "run it again" learning cycle can be added later.)

### 2.3 Anti-goals (failure even if it "works")

- An assistant that states something false, or presents a guess as fact.
- A noisy assistant: replying to chatter, "same", social messages, peer-directed questions, or questions a leader already answered.
- One organization's messages or knowledge appearing in another organization, or one group's agent gaining Messaging history access to another group.
- Disclosing anything about another student, broadcasting a student's personal registration/waitlist/check-in status publicly in a group, or disclosing non-public activity data.
- Leaders having to configure anything before getting value.
- The AI Engine becoming a second, unauditable copy of activity data that Core owns.

---

## 3. Constraints

- **Core** owns users, organizations, activities, registrations, attendance, stamps, certificates. Facts Core owns (dates, times, venues, deadlines, capacity, counts, registration status) are always read live from Core, never stored as knowledge.
- **Messaging** (`campusly-messaging`, frozen Schema v6 / F8) owns conversations, membership, leader (`manager`) roles, messages (with `created_at`, same-room `reply_to_seq`, validated `mentions`, optional bounded JSON `metadata`, and 30-second sender self-recall tombstones), and durable member-scoped event subscriptions (`/v1/subscriptions*`). An AI agent is an ordinary principal (`kind=agent`) subject to the same membership checks as a human. Only a Messaging service principal can change roles.
- **The AI Engine** is a separate service. It never gets Core's database access.
- AI outages never block messaging or Core.
- Model output and message content are untrusted. Identity, organization, group, activity and asker always come from trusted run context (resolved from Messaging's trusted `LeasedDelivery.conversation_id`), never from the model.
- Messaging's durable event delivery (**F8**, Schema v6 `/v1/subscriptions*`, scope `events:consume`, `kind == "agent"`) is the primary intake transport (§7.2); a cursor-polling fallback stays behind the same intake interface for local tests or degraded environments.
- Earlier chat and assistant work in Core and H5 (`feature/activity-messaging-m1`, `feature/group-messaging`, `feature/campusly-assistant-*`, `feature/personal-assistant-*`, `feature/ai-integration*`, `feature/ai_qna_evaluation`, H5 `feat/local-activity-messaging-l4`, `feat/president-ai-voice-chat`) is **abandoned** (owner). Nothing is ported and there is no chat data to migrate; chat is built on `campusly-messaging`.
- Group messages are in **English** (owner), so rules-first question detection is viable.
- The model is reached through an **OpenAI-compatible API** the owner provides (base URL, key and model name are configuration).

---

## 4. Approaches considered

| | Approach | Trade-off | Verdict |
|---|---|---|---|
| **A (v6 F8)** | Separate AI Engine service; **multi-room `agent` principal** (one per org in production, or one shared agent principal in dev) with one F8 member-scoped subscription covering all groups it joins | Matches frozen Schema v6 `UNIQUE (app, principal) WHERE scope_kind = 'member'`: one consumer loop per `agent_sub` covers every joined group with strict per-conversation FIFO and engine-enforced `members.joined_seq`. With one `agent` principal per org (`agent:org-<org_id>`), Messaging enforces cross-org isolation while AI Engine enforces per-group isolation strictly from trusted `conversation_id` | **Chosen (updated for frozen Schema v6 F8)** |
| A-old | Separate AI Engine service; one `agent` principal + polling loop per group | Does not fit F8 multi-room durable consumption (would create one subscription and consumer loop per group instead of leveraging Schema v6 multi-room `member` subscriptions) | Superseded by A (v6 F8) |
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
- **The assistant:** every group has its organization's multi-room assistant principal (`agent_sub`, e.g. `org-<org_id>`, or a shared `campusly-assistant` principal in local dev) added as a member when the group is created. Each group has an explicit mode: **`auto`** (default for groups covering activities), **`mention_only`** (default for general/social groups with no linked activities), or **`off`**, plus temporary pause (`"@assistant pause for 1 hour"` or from settings). The group header shows the assistant status; abnormal states (paused, off, or no activities linked) show an inline notice, and assistant messages carry an agent badge.

### 5.2 What triggers it

For every new message in the group:

1. **Ignore** messages from any agent, including itself.
2. **Pause / resume commands:** a leader mentioning `@assistant pause ...` or `@assistant resume` updates `paused_until`.
3. **Chatter & tombstone filter (before leader extraction):** redacted tombstones (`redacted_at` set) and social chatter (`"same"`, `"+1"`, `"thanks"`, `"ok"`, `"lol"`, emoji-only and social acknowledgements) are ignored — **except** when a leader's message is a direct `reply_to_seq` to an open escalation (where `"Yes"` or `"No"` is a real answer). When `message.redacted.v1` arrives for an earlier leader message, any knowledge item sourced from that recalled message is soft-removed.
4. **Mode gate:** if the group is `off` or paused, enqueue no question runs. In `mention_only` mode, only `@assistant` mentions trigger question runs.
5. **Mentioned** (`@assistant`): always handled as a question (when not `off`/paused).
6. **Not mentioned (`auto` mode):** ignore messages that `@mention` a non-leader human peer (e.g. `"@Vishnu are you coming?"`). Otherwise a cheap rule check decides whether the message is a question about an activity (`?`, question starter, leader mention + question, activity name). For clear questions in a single-activity group, go straight to the main answer run (which can return `silent`) instead of spending an extra detector LLM round-trip; use a small detector model only when uncertain.
7. **Leader messages** (non-chatter, or replying to an open escalation) are processed for knowledge (§5.4) whenever the group is not `off`.
8. **Smart coalescing:** complete questions (ending in `?` with ≥ 4 words, or explicitly `@mention`ing `@assistant`) use a short coalescing window (~0.5–1 s); short or incomplete fragments wait ~4 s to join multi-message bursts.
9. At most one run per group at a time; groups run concurrently.

### 5.3 Which activity a question is about

- If the group covers one activity and the question doesn't name another, it is about that one.
- If the group covers **2–3 activities** and the student asks a short factual question (venue, date, deadline, registration close) without naming one, the assistant answers **all covered candidates concisely in one reply** rather than forcing a multi-turn disambiguation. Only ask `"Which activity?"` if the group covers >3 activities, the answers are long/divergent, or the question needs escalation and the target activity is unclear.
- If the question names an activity owned by the **same organization** (even if not linked to this group), the assistant answers from both live Core public details **and** matching knowledge items stored in the AI Engine across any group of that same organization (§5.4).
- If the question names a published activity belonging to **another organization**, it is answered from that activity's **public details only** (§5.5).

### 5.4 Knowledge: how leaders' words become answers

Knowledge is stored in the AI Engine per group with its `org_id` and `activity_id` (when about an activity), built from:

1. **The detail page and Core data** of the relevant activity — read live every run, never copied.
2. **Leader statements in the group** — non-chatter messages from the group's current leaders. Each is checked for knowledge: an answer to a question, an announcement, or a "not decided yet" ("certificates: waiting on the teacher"). Extracted automatically with **no confirmation tap** and **no complex scope classifier** (owner). To make silent learning transparent and safe, the H5 UI renders a subtle **leader-only inline notice** on the leader's message (`Remembered · Undo`) wired to immediate removal.

Each knowledge item records: `org_id`, `group_id`, topic, the activity it concerns (or none, for group-wide items), statement, status (`answer` or `pending`), source message id, author, time, and which item it supersedes. Rules:
- Knowledge never stores Core-owned facts as truth. If a leader states a Core-owned fact that differs from Core, that is recorded on a **conflict** (§5.6), never as a clean knowledge item.
- A leader's later statement that explicitly updates an earlier one on the same topic ("deadline moved to Friday") supersedes it.
- A `pending` item becomes `answer` when a leader posts the answer.
- Students' statements never become knowledge.
- **Same-org activity sharing, zero cross-org leaks (owner):** within the AI Engine database, an assistant answering a question about an activity owned by its organization may read active `knowledge_items` matching that activity from **any group in the same organization**. The assistant's Messaging credential still only has access to its own group — it never reads another group's Messaging message history. Knowledge never crosses between different organizations. When citing a knowledge item learned in another group of the same org, the source label cites author and date (and source group name if useful) without an in-room message jump link.
- Leaders can see, add/edit, and remove knowledge items in the Assistant tab of Group Info (§5.8), or tap **Undo** directly on their message in chat. Removing an item stops it being used immediately.
- **No closed-loop bot replies (owner):** when a leader later posts an answer that resolves an open escalation or a pending topic, the engine silently updates knowledge and closes any matching open escalation. It does **not** post an extra `"Answered by ..."` reply; Messaging handles ordinary reply, mention, and message notifications.

### 5.5 How it answers

Each handled question ends in exactly one outcome:

| Outcome | When | What the group sees | Leaders notified? |
|---|---|---|---|
| **Answer** | Grounded in live Core facts, the detail page, this group's knowledge, or same-org activity knowledge | A reply with the answer and structured source citations ("From the activity page", "Chandra · 10 Dec") | No |
| **Not decided yet** | Matching knowledge has the topic marked pending | "Not decided yet — the organizers will post it here." | No |
| **Already with the organizers** | The same question is already escalated and still open | A friendly reply as if answering for the first time: "The organizers have this question and will answer here." | No — the open escalation already covers it |
| **Organizers confirming** | Sources conflict (§5.6) | "The organizers are confirming this." | Yes, as a conflict |
| **Public details only** | About a published activity from **another organization** whose public details don't fully answer it | The public facts it does have, and "For anything else, ask its organizers." | No |
| **Personal status** | Student asks about their **own** registration, waitlist position, or check-in status in a group | Points them to the room's top activity bar: "Tap the activity bar at the top to check your own registration and check-in status." | No |
| **Passed on** | About a covered/same-org activity (or the assistant was mentioned), and nothing grounds an answer | "I've passed this to the organizers." | Yes, immediately |
| **Decline** | Asks about **another** student or non-public data | "I can't share that here — please ask an organizer." | No |
| **Silent** | Not a question about an activity, peer-directed message, or a leader already replied to it | Nothing | No |

Rules:
- **Never invent.** If the sources do not state it, the outcome is *Passed on* (or *Public details only* for another org's activity), not a plausible answer.
- **Repeat questions are answered again**, nicely, every time, as if for the first time (owner).
- **Audience rule:** Anyone with the link can be in a group, so in a group the assistant discloses only public activity details and matching same-org knowledge. Personal registration/waitlist/check-in status is **never** posted publicly in a group — the assistant directs the asker to the room's top activity status header (which H5 loads privately for the viewer). Anything about another student, or non-public data, is declined in place.
- It never reveals other organizations or raw messages from other groups.
- **Structured metadata:** The AI Engine validates the model's typed `AnswerDecision` in deterministic code and attaches a strictly-typed JSON `metadata` object aligned with `cams-h5` (`v: 1`, `outcome` in `answer | undecided | passed-on | already-escalated | confirming | public-only | choose-activity | personal-status | decline`, `headline`, `body`, validated `sources`, `suggestions`, optional `topic`/`activityId`, obeying Messaging's strict `metadata` bounds: `<= 4096` canonical UTF-8 bytes, depth `<= 6`, `<= 64` keys, key length `1..64`, array length `<= 64`, `<= 128` nodes, strict safe integers `|n| <= 2^53 - 1`, no floats) alongside the required plain `text` fallback when sending through Messaging. H5 renders rich outcomes and clickable sources from `metadata` and falls back cleanly to `text`.
- Answers are short and are posted as same-room replies (`reply_to_seq`) to the question.

### 5.6 Conflicts

A conflict is:
- two leader statements in the group on the same topic that disagree, where neither clearly updates the other; or
- a leader statement that disagrees with a Core-owned fact of a covered activity ("deadline is Thursday" while the activity says Friday).

Conflicts are tracked separately from clean `What the assistant knows`: conflict details (conflicting leader quotes/message ids, disputed Core field and value, summary) are stored directly on the `conflict` escalation record so disputed Core facts never pollute `knowledge_items`.

On a conflict the assistant does not pick a side. Students asking about that topic get *Organizers confirming*. All leaders get one notification naming the conflicting statements. Leaders resolve a conflict in one tap from the Assistant tab (§5.8):
- **Leader vs. leader:** choose the winning answer (supersedes the losing item, closes the conflict, optionally posts a short clarification in chat).
- **Leader vs. Core:** confirm the activity page is right (closes the conflict) or jump straight to editing the activity in Core.
A conflict also resolves automatically if a leader posts a new statement that clearly settles it or edits the activity in Core so statements agree.

### 5.7 Escalation to leaders

- Recipients: **all current leaders** of the group (owner).
- Timing: **immediately** when the outcome is *Passed on* or a conflict is found (owner).
- Delivery: a push notification through Core's existing per-user push (`send_push_to_user`, `CAMS/app/services/webpushr_service.py`) that opens the question in the group (with the composer pre-filled to reply to it).
- An escalation closes silently when a leader replies to the question, posts an answer that settles the topic, resolves the conflict, or dismisses it in the panel. Closed escalations do not notify again.

### 5.8 Leader panel (Assistant tab in Group Info)

For leaders, Group Info is split cleanly into **Group** (details, members, invite, leave/delete) and **Assistant** (visible to leaders only):

- **Conflicts:** actionable 1-tap resolution cards (pick canonical answer / confirm Core fact / jump to edit activity), separate from clean knowledge.
- **Open questions:** unanswered escalations linking straight into chat with `reply_to` pre-filled; dismiss.
- **What the assistant knows:** clean active knowledge items with source, author and time; add/edit and remove (plus inline **Undo** directly on leader messages in chat).
- **Activities this group covers:** link / unlink (rule in §5.1).
- **Settings:** mode (`Auto-answer`, `Mention only`, `Off`) and temporary pause.

### 5.9 Draft reply (private questions)

- In a one-to-one conversation, a user who leads at least one group sees an inline **Draft reply** action on incoming student questions (as well as in the long-press menu for older messages).
- The assistant writes a reply grounded in the public details of the relevant activity and the knowledge of the organizations/groups that user leads, naming the source it drew from (and saying so when ambiguous or unanswered).
- The draft is returned only to that user, who edits and sends it as themselves. The assistant never joins, reads or posts in one-to-one conversations.
- When a leader manually answers a DM question that the assistant couldn't answer, the client may offer a one-tap post-send prompt to save that answer into a led group's knowledge.
- Input is the message text the user's client sends (optionally the few messages before it). This gives the assistant nothing the user could not already see.

### 5.10 Names

The assistant refers to people by their Campusly user name (`users.name` in Core) — e.g. "Chandra · 10 Dec". Nothing more (owner).

---

## 6. Worked examples

**Answered.** A group covers Code Sprint. Student: "do we need to bring a laptop?" The detail page says "Bring a laptop with Python 3." Reply: "Yes — bring a laptop with Python 3 installed (from the activity page)." No leader is notified.

**Not decided yet.** A leader earlier posted "Certificate date depends on the teacher, we'll tell you." A student asks "when do we get certificates?" Reply: "Not decided yet — the organizers will post it here." Two weeks later a leader posts "Certificates ready Friday at B201." The engine silently updates the knowledge item to `answer` (showing a leader-only inline Undo on the leader's message, with no extra closed-loop bot reply). The next asker gets "Friday at B201 (Chandra · 28 Dec)."

**Passed on, then asked again.** "Can we submit in Java?" Nothing covers it. Reply: "I've passed this to the organizers." Both leaders get a push. Another student asks the same five minutes later: "Good question — the organizers have it and will answer here." No second push. Chandra replies "Java is fine"; the escalation closes silently and the statement becomes knowledge (with an inline Undo for Chandra).

**Same-org cross-group knowledge.** Later, in `CESS Members` (same organization), a student asks "Can we submit Code Sprint in Java?" Without ever reading `Code Sprint 2026`'s Messaging history, the AI Engine finds the org's active knowledge for Code Sprint and answers: "Java is fine (Chandra · 13 Dec · Code Sprint 2026)."

**Other-org activity.** A student asks "when does registration for the Debate Cup close?" (run by another organization). Reply from its public details only: "Registration for Debate Cup closes 20 Dec, 23:59. For anything else, ask its organizers."

**Personal status.** A student asks "Am I registered / on the waitlist?" Reply: "Tap the activity bar at the top to check your own registration and check-in status." No personal status is posted publicly in the group.

**Several activities.** A group covers Code Sprint 2026 and Code Sprint Finals. "What's the venue?" — if recent messages point to the finals, it answers for the finals; otherwise, since there are only 2 covered activities and the fact is short, it answers both concisely in one reply.

**Conflict.** Leader A posted "submission deadline Thursday 23:59"; the activity says Friday. A student asks about the deadline: "The organizers are confirming this." Leaders get a conflict alert and see a 1-tap resolution card in the Assistant tab (keep Friday / update the activity).

---

## 7. Architecture

```mermaid
flowchart LR
  H5[H5 app] -- user session --> Core
  H5 -- messaging credential --> MSG[Messaging]
  Core -- "provision groups, leaders,\nassistant member" --> MSG
  Core -- "Core→AI JWT: draft reply,\npanel, group registration" --> AIAPI[AI API]
  MSG -- "new messages (F8 primary)" --> AIIN[AI intake]
  AIAPI --> AIDB[(AI PostgreSQL)]
  AIIN --> AIDB
  AIDB --> W[AI workers]
  W -- "AI→Core JWT: public activity view,\nnotify leaders, names" --> Core
  W -- "agent credential per agent_sub\n(minted by Core)" --> MSG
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
| `intake` | Consumes durable events per `agent_sub` via **Messaging F8** (`/v1/subscriptions*`, scope `events:consume`, `kind == "agent"`), with cursor polling (`GET /v1/conversations/{id}/messages?after=<cursor>`) kept behind the same `IntakeTransport` interface for local tests/fallback. Deduplicates transactionally by `(subscription_id, event_id)`; handles all 5 versioned `event_type`s (`message.created.v1`, `message.redacted.v1`, `member.added.v1`, `member.removed.v1`, `conversation.deleted.v1`) and ignores unknown `event_type`s; handles `410 cursor_expired` via drain → history resync → explicit `reset`; resolves `group_id`/`org_id` strictly from trusted `conversation_id`; runs chatter-first trigger rules (§5.2), smart coalescing, and atomic run enqueue before immediately `ack`ing Messaging |
| `execution` | PostgreSQL-backed run queue (`FOR UPDATE SKIP LOCKED`, leases with fencing, bounded retries, crash recovery, per-group serialization). No transaction open during model or tool calls |
| `agents` | The question run and the leader-statement run; per-run limits (wall clock, model requests, tokens) |
| `tools` | Read-only tools: public activity view and activity lookup by name (Core); group history above the history floor (Messaging, strictly using the group's `conversation_id` from trusted run context); this group's knowledge plus same-org activity knowledge (AI DB). Organization, group, covered activities and asker come from run context |
| `knowledge` | Knowledge items (org-scoped, `stated_at` from `Message.created_at`), supersession, pending topics, redaction retraction, conflicts (with structured conflict details), escalations |
| `delivery` | Builds strictly-typed bounded JSON `metadata` aligned with `cams-h5` from the validated decision and posts replies (`text` + `reply_to_seq` + `metadata`) as the group's `agent_sub` with a Messaging idempotency key derived from the triggering message id and outcome |
| `credentials` | Caches short-lived `agent` credentials keyed by `agent_sub` (minted by Core or dev Ed25519 minter locally); signs AI→Core JWTs |

**Context per question run:** system instructions; trusted run context (organization, group, covered activities, asker); live public details of the relevant activity; all active knowledge items of this group **plus** matching same-org activity knowledge items from other groups of the same org; a bounded window of recent group messages; open escalations and conflicts.

### 7.3 Technology

Carried over from the earlier design: Python, FastAPI, Pydantic / Pydantic AI, HTTPX, PostgreSQL, SQLAlchemy 2.x, Alembic, asyncio, PyJWT + cryptography (EdDSA), uv, pytest, Ruff, Pyright, structured logs and basic metrics, Docker Compose. The model is called through the owner's **OpenAI-compatible API** (base URL, key, model names from configuration; a cheaper model may be configured for question detection). A deterministic fake model for tests.

### 7.4 Authentication

| Direction | Mechanism |
|---|---|
| H5 → Core | Existing session |
| H5 → Messaging | Messaging credential issued by Core |
| Core → AI | Ed25519 JWT signed by Core, `aud campusly-ai-v1`, `actor_id`, scopes, ≤ 10 min |
| AI → Core | Ed25519 JWT signed by the AI Engine, `aud campusly-core-ai-tools-v1`, narrow scopes |
| AI → Messaging | Short-lived `messaging+jwt` (`<= 600s`) for each multi-room `kind=agent` principal (`agent_sub`, carrying `events:consume`, `history`, `send`, `members:read`), minted by Core (or dev Ed25519 minter locally) |

Keys come from configuration; `kid` rotation; tokens never logged. Messaging credentials never authorize AI endpoints and vice versa.

---

## 8. Required changes outside the AI Engine

IDs reuse the earlier change lists where the item is the same.

### 8.1 Messaging (Implemented in Frozen Schema v6 / F8)

| ID | Change |
|---|---|
| M1-lite | Optional bounded JSON `metadata` field (`jsonb` in Postgres) on messages; `text` required as plain fallback (Schema v5/v6) |
| M2 | `reply_to_seq` (`int64`, same-room strictly earlier seq; redacted target allowed) — answers are replies (Schema v5/v6) |
| M3 | `mentions` (`[{"kind", "sub"}]` on send, sorted `["kind:sub"]` on read, 0..32 distinct current members including `agent` principals) (Schema v5/v6) |
| F8 | Durable member-scoped `agent` event consumption (11 `/v1/subscriptions*` routes, `events:consume`, 5 versioned event types, engine-enforced `members.joined_seq`, 7-day retention & fail-closed `410 cursor_expired`) (Schema v6) |

### 8.2 Core

| ID | Change |
|---|---|
| C1 | Messaging integration: credentials for logged-in users; a Core service principal for provisioning |
| C2 | Group registry: `org_id`, `conversation_id`, `agent_sub`, `agent_joined_seq`, leaders, linked activities. Activity creation creates a linked group by default (`mode='auto'`; creator + president as leaders; a "create group" option the creator can turn off; keyed provisioning so retries are safe). General groups without linked activities default to `mode='mention_only'`. On any group creation, add the group's assistant as a member and register it with the AI Engine (including `org_id`). Leader add/remove goes through Core (sets the Messaging role, records the leader). Link/unlink activities (caller must be a group leader **and** hold edit rights on the activity). Group deletion removes the assistant and tells the AI Engine |
| C3 | Mint agent Messaging credentials for agent subjects in the registry |
| C4 | Service authentication both ways (§7.4) |
| C5 | Public activity view for the AI: field allowlist over **published** activities (including `org_id`, title, description, category, sessions with dates/times/venues, registration open/close, capacity, remaining spots, waitlist, team mode and size, stamp-rule descriptions); lookup of published activities by name. Excludes reviewer emails, questionnaires and answers, any student's personal registration/check-in data (personal status is read directly by H5 for the viewer's own top activity header), drafts, internal settings |
| C9 | Notify-leaders endpoint for the AI: given a group and a message reference, push to its current leaders via `send_push_to_user` |
| C10 | Proxy endpoints for H5: Draft reply, leader Assistant tab (open questions, 1-tap conflict resolution, knowledge list/add/edit/remove, mode & pause settings) |
| C11 | User names: map Messaging subjects to `users.name` |

Not needed in v1 (from the earlier list): the permission-service refactor (C6), approval receipts (C7), the full event feed (C8), idempotent activity creation, principal directory, activity essentials.

### 8.3 H5

Prerequisites (chat itself, not AI work, owner confirmed): generic groups with invitation links, leaders and deletion; a "create group" option (on by default) in activity creation; one-to-one conversations; notifications for replies and mentions. AI-specific: structured assistant reply rendering from `message.metadata` (with plain `text` fallback, compact rows for low-content outcomes, clickable activity/in-room sources, no typing indicator, no closed-loop card); top-header viewer activity & personal-status pill/sheet; leader-only inline `Remembered · Undo` chip on leader messages; Group Info split into **Group** / **Assistant** tabs (separate 1-tap Conflicts, Open questions with pre-filled reply, Knowledge list/add/edit/remove, Linked activities, Mode + Pause settings); inline **Draft reply** in one-to-one conversations (plus long-press and optional post-send save-to-knowledge); push deep link into the question. Voice transcription is the owner's separate work and arrives as text.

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

**Automated tests (builder):** the engine's behavior is tested with a deterministic fake model — trigger rules (chatter-first, mode gate, peer mentions), activity resolution (one, several, same-org, other-org), each outcome in §5.5 (including `personal_status` and structured `metadata`), knowledge supersession, pending → answer (silent, no closed-loop reply), conflicts (with structured conflict details), escalation once, repeat questions answered again without a second push, the audience rule, same-org activity knowledge sharing vs strict cross-org isolation and per-group Messaging history isolation, prompt-injection attempts against run context, duplicates and crash recovery. These test the engine's logic, not answer quality.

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

### Owner revisions (14 December 2026)

- **Auto-learn visibility without scope classification:** Keep automatic extraction from leader messages with no confirmation tap and no extra scope classifier; surface a subtle leader-only inline **Undo** on remembered leader messages in chat.
- **Personal status stays off the group feed:** H5 shows a viewer-specific activity/status bar at the top of the room; when a student asks about their own registration, waitlist, or check-in status in chat, the assistant points them to that top header instead of fetching/posting personal status publicly.
- **Same-org activity knowledge sharing:** Within the AI Engine DB, any group's assistant may read active knowledge items from other groups in the **same organization** when they match the asked activity (Messaging's per-group agent isolation stays completely intact; cross-org isolation remains absolute).
- **Drop closed-loop replies:** No `"Answered by ..."` bot messages when leaders answer later. Knowledge updates and escalations close silently; Messaging handles normal notifications.
- **Structured JSON `metadata` on Messaging messages:** The AI Engine builds validated outcome/source metadata in Python code and sends it in a Postgres `jsonb` `metadata` column alongside plain `text` fallback.
- **Messaging F8 primary; no typing indicator or streaming.**
- **Chatter-first trigger ordering:** Filter leader chatter before `leader_statement` extraction (except direct replies to open escalations).
- **Conflicts separated from clean knowledge** with 1-tap resolution actions, and Group Info split into **Group** / **Assistant** tabs for leaders.
- **Explicit group mode:** `auto`, `mention_only`, `off` (in addition to temporary pause).
- **Keep leader escalation notifications as-is for v1** (no delay/backup routing tiers).

### Owner revisions (22 December 2026 — Frozen Schema v6 F8 & Vertical Milestones)

- **Multi-room `agent` principal (Schema v6 F8):** Replace per-group agent polling with multi-room `agent` principals (`agent_sub`, defaulting to one per organization `org-<org_id>` or a shared `campusly-assistant` in dev) using Schema v6's single member-scoped subscription per `(app, principal)` (`events:consume`, `kind == "agent"`). Key `AgentTokenCache` and F8 consumer loops by `agent_sub`, resolve `(group_id, org_id)` strictly from trusted `LeasedDelivery.conversation_id`, and deduplicate transactionally by `(subscription_id, event_id)`.
- **Schema v5/v6 message alignment:** Use `reply_to_seq` (`int64`), `Message.created_at` for `stated_at`, wrapped `HistoryResponse {"messages", "last_seq"}`, redacted tombstones (`text: str | None`, `redacted_at`), `mentions` send/read shapes, and bounded `metadata` aligned with `cams-h5` (`outcome` kebab-case enum + `headline`/`body`/`sources`/`suggestions`).
- **Vertical UX-visible milestones:** Structure delivery into M1 (Engine core + live question loop + H5 metadata/`@Assistant` wiring), M2 (Leader auto-learning + redaction retraction + conflicts + same-org sharing + inline `Remembered · Undo`), M3 (Real `CAMS` Core integration + Leader Assistant tab + push), and M4 (DM `Draft reply` + activity-edit conflict re-check + hardening), testing live against OpenCode Go (`deepseek-v4.1-flash`).

### Designer's calls (owner may override)

- Core's group registry is the authoritative list of leaders and `org_id`; leader changes go through Core.
- Owner confirmed: linking requires group leadership **and** edit rights on the activity; every group gets an assistant on creation (`auto` when activities are linked, `mention_only` otherwise); a repeat of an open escalated question gets a friendly reply but no second push; Draft reply is offered to anyone who leads at least one group.
- Before publication, the assistant answers about the activity only from the group's / same-org activity knowledge.
- Questions about activities from **another organization** are answered from public details only, never escalated to this group's leaders, and never use another org's knowledge.
- Escalations are delivered as push notifications that open the question (with `reply_to` pre-filled).
- All of a group's knowledge (plus matching same-org activity knowledge) goes into each run; no vector retrieval step.
- Draft reply is offered in one-to-one conversations only (via inline action + long-press), with optional post-send prompt to save a manual answer to a led group's knowledge.
- The AI Engine follows the CAMS engineering rules (`CAMS/AGENTS.md` and its linked constitution).

---

## 12. Left to the builder

Exact question-detection rules and the small model; coalescing window length; recent-message window size; token budgets and rate limits; retry/backoff values; topic matching for knowledge and repeat questions; activity-name matching; wording of assistant messages; Draft reply transport (synchronous with timeout, or polling); internal module boundaries; how Core tells the engine about new and deleted groups (call on provisioning plus a reconcile listing is acceptable).

No owner calls remain open.
