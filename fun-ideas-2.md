# Fun Ideas 2 — Brainstorming Session

## User

> **V3-M2-M0** is merged into `development`, all 4 local repositories are pulled and up to date, and both parallel implementation threads are now running.
>
> ### 1. Merged & Synced `development` Branches
> - **PR merged & linked:** [chandra-deb/campusly-ai-engine#25](https://github.com/chandra-deb/campusly-ai-engine/pull/25) (temporary V3-M2-M0 worktree and remote branch cleaned up).
> - **Local `development` heads (all synced with `origin/development`):**
>   - `campusly-ai-engine`: `bb94ff0` (includes all frozen V3-M2-M0 specs, contracts, ADR, and frontend guide)
>   - `CAMS`: `4dd967a3`
>   - `cams-h5`: `01ff300`
>   - `campusly-messaging`: `c84d7e9` (Schema v6 `f8-verified`, read-only)
>
> ### 2. Launched Parallel Implementation Threads
> 1. **Backend Lockstep (`V3-M2a` `campusly-ai-engine` + `V3-M2b` `CAMS`):**
>    - [V3-M2a \& V3-M2b: AI Engine + Core Command Center](t3-thread://v2/037f4caa-9db8-4fb6-83ad-0cddad536a66/mcp:launch:fd1599cb172878a38e2aa1c0f3350d8b829ec723788d5697088a5059b793618e)
>    - **Model:** `antigravity` / `gemini-4-neon` (`thought_level: xhigh`)
>    - **Worktrees:** Isolated `CAMS` + `campusly-ai-engine` worktrees branched from `origin/development` on `v3/m2-backend-command-center` (`cams-h5` and `campusly-messaging` untouched).
>    - **Scope:** Migration `0005_v3_m2_command_center`, 3-layer `org_notice` guard, 4 new `Core -> AI` routes + idempotent conflict/knowledge keys, `'personal_dm_inbound_card'` + dual-DM confirmations, lockstep `extra="forbid"` DTOs & 15 actions, zero-migration `CAMS` `group_notice.send`, flush-only delegation helpers, two-phase dry-run + Step 2b TOCTOU live Messaging execution pre-flight, cross-family review, full real-Postgres tests, and live `CAMS` ↔ `campusly-ai-engine` loopback conformance.
>
> 2. **Parallel Frontend (`V3-M2-UI` `cams-h5`):**
>    - [V3-M2-UI: Personal Assistant Command Center (cams-h5)](t3-thread://v2/037f4caa-9db8-4fb6-83ad-0cddad536a66/mcp:launch:0445b9177a5e1c273cabc20c0676ea1b41f7dbf85f7823c380d1ef6056590252)
>    - **Model:** `opencode` / `opencode-go/deepseek-v4.1-flash` (`variant: max`)
>    - **Worktree:** Isolated `cams-h5` worktree branched from `origin/development` on `v3/m2-ui-command-center`.
>    - **Scope:** Human `org_notice` metadata + `✦ Official Notice · <Org>` badge (no duplicate title), extended wire/view models (`group_id` vs `conversation_id`, `org_members`/`presets` hydration), `<PersonalProposalCard>` renderers for all 15 actions + `+ Added`/`− Removed` diffs + `Request from <Name>` / `Decline` / `Declined` UX + 3-state partial delivery, expanded power-aware starter chips, full mock fixtures, `type-check` / `test` / `test:push` / Android guardrails, and headless Chrome `430×932` & `360×800` screenshots (saved outside git).
>
> Both threads are configured to commit cleanly locally and stop before pushing, opening PRs, or merging until your review.

done, verified, tagged,, now whats next?

## Assistant

**V3-M2 is merged, verified, and tagged (`v3-m2-verified`)** — so the next planned milestone from the roadmap is **V3-M3: Application Review & Event-Day Ops Copilot**, which is the highest day-to-day time-saver left in the pipeline.

## Recommended next: **V3-M3** (freeze **V3-M3-M0** first, then parallel build)

**Pillar 1 — Application Review & Smart Triage Copilot** ([post-v2-brainstorm.md:118](/home/chandra/Projects/campusly-ai-engine/docs/specs/2026-12-25-post-v2-brainstorm.md:118))
- Bounded `list_activity_applications(activity_id, status=PENDING, limit<=25)` with `<untrusted>` framing around every questionnaire answer.
- Real Core `batch_review_registrations` (atomic/idempotent, capacity + waitlist policy checks, controlled student notifications).
- `<PersonalProposalCard>` grouped into **Approve (N) / Waitlist (M) / Reject (K)** with rationale + notification-impact summary, `r1 → r2` refinement, optional `cancel_registration` / `promote_waitlist`.

**Pillar 2 — Live Event-Day Ops** ([post-v2-brainstorm.md:138](/home/chandra/Projects/campusly-ai-engine/docs/specs/2026-12-25-post-v2-brainstorm.md:138))
- Live Pulse attendance report (volunteer shift status, scan velocity, `total_unscanned` fixing the silent cap-at-50 bug).
- `mark_attendance_manual` (with reason), Special Checks via chat (`create_special_check_window`, `toggle_special_check_window`, `bulk_mark_special_check` — works on Android/H5), signed CSV export.
- No-Show & student blocks (`list_org_blocks`, `list_repeat_no_shows`, `create_org_block`, `unblock_student`), guarded `cancel_activity`/`complete_activity`, server-side activity clone.

**Pillar 3 — High-leverage UX & correctness polish** ([post-v2-brainstorm.md:160](/home/chandra/Projects/campusly-ai-engine/docs/specs/2026-12-25-post-v2-brainstorm.md:160))
- Contextual `✦ Ask Assistant` buttons on Dashboard / Manage Activity / Registrations / Roster.
- Parallelize `_prefetch_today_activities` (big DM latency win), CJK/English time parsing, stuck `executing`/typing states, and the small security guards (volunteer guessed-ID hole, `cloned_from_activity_id` org check, `<untrusted>` normalization).

## Other candidates if you want a different direction

| Option | What it adds | Trade-off |
|---|---|---|
| **V3-M4 — Team Mode revival** | Port 13 commits from `origin/feature/team-registration` to `cams-h5`, audit all TEAM gates in `CAMS` + add `team.manage` | Frontend-heavy; best done after M3 |
| **V4 — Proactive & Push** | Real push delivery (`notify-leaders` → Webpushr/Android), Pre-Event Readiness Radar, Morning Digest, Post-Event Wrap-Up + editable Org Playbooks | Needs notification provider/credentials decision |
| **V4 — Multimodal** | Poster/flyer/WeChat text → instant activity proposal, real voice input, name-list photos → bulk volunteers/special checks | New storage/vision plumbing |
| **Robustness hardening** | HTTP retry/backoff + LLM fallback + token caps, unified metrics/trace IDs, durable escalation outbox, concurrent worker pool | Invisible to organizers; lower immediate payoff |
| **Writing & eval pass** | Living report, blogs, teaching chapters, golden eval harness against frozen tags | Deferred per roadmap until core dev finishes |

**My suggestion:** freeze **V3-M3-M0** specs/contracts next (same flow as V3-M2-M0: cross-family review against all 4 repos, anchor checks, then parallel backend + UI), and fold in the quick correctness/security fixes (Pillar 3) since they touch the same Personal Assistant files. Say the word and I'll kick off the V3-M3-M0 contract freeze.

## User

mm...how currently the memory layers are? how the personal agent get group ai agent knowldege?

## Assistant

Right now the system has **no vector DB / embeddings / semantic search** — "memory" is a layered set of PostgreSQL rows + bounded Messaging history + live Core lookups.

## Current memory layers

| Layer | Where it lives | What it remembers | Lifetime |
|---|---|---|---|
| **1. Conversation transcripts** | `campusly-messaging` (Schema v6) | Group chat messages and Personal DM messages; read by AI Engine via Messaging `history()` | Durable in Messaging; AI Engine reads only a bounded window: group runs `recent_messages=30`, Personal DM fetches `20` and renders the last `15` ([settings.py:59-60](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/settings.py:59), [personal_prompts.py:318-324](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/personal_prompts.py:318)) |
| **2. Group knowledge + escalations** | AI Engine Postgres `knowledge_items`, `escalations` ([models.py:152](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/db/models.py:152), [models.py:209](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/db/models.py:209)) | Structured facts (`org_id`, `group_id`, optional `activity_id`, `topic`, `statement`, `status`, `source_kind`, `author_sub`, `stated_at`); unresolved student questions & conflicts; supersession/removal audit + `client_key` idempotency | Durable; supersede/remove instead of hard-delete; each group owns its rows |
| **3. Personal Assistant working memory** | AI Engine `personal_dms`, `proposals`, `proposal_revisions`; core `ai_personal_dms`, `ai_approval_receipts` | DM room provisioning/cursor; active proposal snapshot + full revision history (injected into every DM turn); member→president request cards; execution receipts | Durable; proposals retained 30 days; no long-term semantic personal memory |
| **4. Dedup / execution state** | `processed_events`, `runs`, Core `ai_approval_receipts` | F8 `(subscription_id, event_id)` dedupe ledger, leased run queue, action receipts/idempotency | Durable, retention-swept |

A Personal DM turn also gets **ephemeral per-turn context**: Core org/powers context, best-effort prefetch of today's live/scheduled activities, current turn, and student-search results — none of it persisted between turns ([personal_dm_run.py:1206-1278](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/personal_dm_run.py:1206), [personal_prompts.py:273-336](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/personal_prompts.py:273)).

## How Group Assistant knowledge is scoped/shared

- **Group question run** loads: (a) all active `knowledge_items` for the local group (including group-wide `activity_id IS NULL`), (b) **same-org sibling-group knowledge only where `activity_id` matches the group's linked activities** via `active_org_activity_items()` ([store.py:156](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/knowledge/store.py:156), [question_run.py:103-112](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/question_run.py:103)), and (c) open local + touching org conflicts, plus public Core activity facts and recent group chat.
- **Leader statement run** (`leader_run`) uses the same local + activity-linked org knowledge view to extract new knowledge, close escalations, and detect conflicts ([leader_run.py:132-225](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/leader_run.py:132)). `org_notice` messages and `skipKnowledgeExtraction` are skipped in all 3 layers to avoid double extraction.
- **DM Draft-reply** (separate helper, not Personal Assistant) loads all knowledge for led groups + **activity-linked only** sibling knowledge, strictly excluding sibling group-wide items and redacting sibling authors/ids ([draft_reply.py:576-663](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/draft_reply.py:576)).
- **Important rule:** group-wide knowledge is never auto-shared across sibling groups. To teach multiple groups the same thing, V3-M2 writes one `knowledge_items` row per target group via `add_group_knowledge` (1–10 groups).

## How Personal Assistant gets Group Assistant knowledge

It is **on-demand via read tools, not pre-injected** into the Personal DM prompt:

1. **`list_org_groups(org_id)`** — Core requires `activity.read_internal` and returns org groups with membership/role flags; `can_manage_assistant` is true only when `assistant_enabled AND caller is a member AND (Messaging manager OR org group_assistant.manage power)` ([ai_tools_v2_service.py:1108-1125](/home/chandra/Projects/CAMS/app/services/ai_tools_v2_service.py:1108), [personal_dm_run.py:594-607](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/personal_dm_run.py:594)).
2. **`list_group_knowledge(org_id, group_id?, q?)`** — takes the groups where `can_manage_assistant=true`, queries `active_items_for_groups()` (active only, optional case-insensitive `ILIKE` substring on `topic`/`statement`, limit 100) and returns items with both `group_id` and `conversation_id` ([personal_dm_run.py:725-780](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/personal_dm_run.py:725), [store.py:214](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/knowledge/store.py:214)).
3. **`list_org_escalations(org_id, group_id?, status?)`** — unified open/closed questions + conflicts across the same authorized groups, including conflict item snapshots and redacted sibling `source_message_id` ([personal_dm_run.py:609-721](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/personal_dm_run.py:609)).
4. The prompt explicitly tells the Personal Assistant to call `list_org_escalations` and `list_group_knowledge` **first** for zero-hop group ops ([personal_prompts.py:173-177](/home/chandra/Projects/campusly-ai-engine/src/campusly_ai/agents/personal_prompts.py:173)).
5. Writes go only through approval cards: `add_group_knowledge` / `update_group_knowledge` / `remove_group_knowledge`, `answer_group_escalation` (optional `save_to_knowledge`), `resolve_group_conflict`, or `post_group_notice` with `save_as_knowledge`. Core's executor calls AI Engine's Leader Panel endpoints after the President/organizer taps Approve.

## Gaps / implications

- No persistent **Personal Assistant long-term memory**: no organizer preferences, no summaries of old DM history, no retrieval beyond the last ~15 messages + active proposal. Older DM context is effectively forgotten unless it was written into group knowledge or a proposal.
- No semantic/vector retrieval for group knowledge either — it's full scoped row injection (group assistant/draft reply) or `ILIKE` search (Personal Assistant). Large knowledge sets aren't ranked or chunked.
- Escalations are event state, not really knowledge until answered and saved.
- That's why "Editable Org Playbooks" (structured recurring memory) and proactive readiness are still in the V4 brainstorm — they'd be genuine new memory layers on top of this.

## User

thanks..one thing, for small scale, don't you think this current solution is robust enough,,and also last 15 message retrival is also more than enough for personal agent since the organizer will use it mostly for work and for that 15 last message in the context is already more than enough...what do you think?

## Assistant

I agree — for the current small-scale, work-oriented usage, this is the right level of robustness. Adding embeddings, summarization, or long-term personal memory now would add complexity, staleness, and failure modes without solving a real organizer pain point yet.

**Why 15 recent messages is enough here**

- Most Personal Assistant interactions are **task-scoped**: "create this workshop" → refine card → approve. The durable `active_proposal` snapshot is injected on every turn independently of chat history, so "change seats to 80" still works even after older messages roll out of the 15-message window.
- The assistant is **stateless by design** between turns except for the transcript, active proposal, and explicit records (group knowledge, Core activities, receipts). That's safer than a fuzzy personal-memory layer that can go stale or get poisoned.
- The prompt only shows the last 15 messages, each truncated to 500 chars, while the **current turn is rendered in full** — that's a sane split: long past messages don't blow the context, but a long current request isn't clipped.
- Config already allows raising the window later (`personal_dm_recent_messages` default 20, max 100; render limit is a prompt slice) with no schema change.

**The only cases where it could bite later**

1. **Multi-constraint drafting** — the organizer gives constraints early ("free for members", "no Friday", "keep last semester's reviewer") then spends 15+ turns on unrelated checks before refining the draft. The proposal still holds the action payload, but the *rationale* behind an older constraint is gone.
2. **Cross-session references** — "like last time" or "same setup as the workshop we discussed yesterday" isn't in the window and isn't anywhere except group knowledge or the old activity record.
3. **No-op side chatter** — long back-and-forth tool checks can push the actual task statement out of the 15-message view. Keeping tool results out of transcript (they are ephemeral) already limits this.

None of those justify new memory infrastructure now. They're exactly the kind of thing **V4 Org Playbooks / session summaries** would address if real usage shows organizers hitting them.

**One small note on robustness at small scale:** the current group knowledge loading is also fine — `question_run` loads all active local + activity-linked org items without a limit and `list_group_knowledge` caps at 100. That's completely fine for a few dozen knowledge items per group; just worth revisiting if some group accumulates hundreds. No action needed now.

## User

thanks..for the next step, pusing the other milestones later, I want to do some other things,, one of them is auto mode so that the agent talks to agents automatically and does something,, but my vision for this is still not clear..and another thing,, maybe it is not doable yes,, but just thinking,, it would be a great time saver once we have organization wide memory(agent/agents) and it will also help the activity creator to answer all the probable questions students may ask based on the experience of the agents in the last activities,, hence activity creator answer all the probable questions training the group agent even before any student raises questions, this will drastcally reduce escalation a lot...

## Assistant

Both ideas are strong — but I'd frame them differently in terms of risk and clarity:

- **Org-wide memory + pre-seeded FAQs:** very doable, fits the existing architecture closely, and directly attacks the biggest remaining pain (escalations).
- **"Auto mode" (agent ↔ agent):** also doable, but "agents talk to each other automatically" is too broad to build safely until we pick one concrete trigger and handoff boundary.

## 1. Org-wide memory + proactive FAQ seeding

This is not a new AI subsystem — it's an extension of what already exists (`knowledge_items`, `escalations`, activity-linked cross-group sharing). Right now memory is per-group, with only activity-linked facts shared across sibling groups and group-wide facts kept local. What's missing is an **org-level memory/playbook** plus a **pre-flight FAQ step**.

A clean design:

**Memory scopes**
- **Activity knowledge** — existing `activity_id` facts for one specific event.
- **Group knowledge** — existing group-specific facts.
- **Org playbook / org memory (new)** — recurring org-wide defaults: rooms, check-in policy, "bring laptop", attendance/certificate rules, usual FAQ answers. Shared read-only across all org assistants, with group/activity facts overriding it. Provenance, author, versioning, and editable/revokable like normal knowledge.
- Optionally keep materialized `knowledge_items` rows per group vs. a shared table — a shared org table with source/provenance is cleaner and avoids N copies drifting.

**Pre-event FAQ seeding workflow**
1. Trigger when an activity is drafted/published or a linked group is created (or a manual "Prepare group assistant" button).
2. Gather signals:
   - Past **closed question escalations** and their answers in the same org / similar activities
   - Previous activity `knowledge_items`
   - Current activity facts from Core (time, venue, capacity, entry mode, approval, sessions, etc.)
   - Org playbook entries
3. Have the AI draft a bounded list of **"Probable student questions"** with proposed answers, tagged by source:
   - `From activity page` (grounded fact)
   - `Reused from similar past activity` (with which activity)
   - `Needs your answer` (unknown — do **not** guess)
4. Present it as a **Proposal Card in Personal DM** (existing approval-card UX): organizer edits/approves per item or in bulk.
5. On approval, write answers into the target group assistant's knowledge using the existing `add_group_knowledge` path (and optionally promote generic ones into the org playbook). Unanswered items become a small checklist for the creator.
6. Group assistant now answers those questions on day 0; track which seeded items actually get hit so the org learns what matters.

**Guardrails you'd want baked in**
- Never auto-write invented answers — only Core/activity facts and explicitly approved historical answers.
- Every answer carries provenance; stale ones get superseded when the activity changes (the existing `activity_recheck` hooks can invalidate activity-linked entries).
- Historical chat is untrusted input too — keep `<untrusted>` framing and no cross-org leakage.
- Deduplicate against existing group knowledge and detect conflicts using the existing conflict machinery.
- Secrets/permissions: playing back org playbook templates is safe; it must not leak member-only or personal DM content into group knowledge.

This is a high-leverage milestone in its own right — probably the single most direct escalation reducer.

## 2. "Auto mode" — how I'd shape it

Right now automation is implicit:
- F8 intake triggers question/leader runs
- `activity_recheck` runs automatically after Core activity edits
- Member → President requests are already a bounded **AI-to-AI handoff** (member's PA creates a proposal card in the President's PA)

To turn that into a clear "auto mode" product, I'd split it into levels:

| Level | Meaning | Risk | Example |
|---|---|---|---|
| **A. Proactive triggers → card** | Event/time trigger causes an agent to prepare a proposal or report; human taps approve | Low, fits current C7 | T-24h readiness check, morning digest, post-event wrap-up, pre-seeded FAQ card |
| **B. Agent-to-agent handoff** | Agent A detects a need and sends a bounded, typed request card to the right human/agent B; approval still required for side effects | Moderate; needs loop/rate controls | Group assistant unanswered question → organizer's PA answer card; member PA → President PA publish/leader request |
| **C. Autonomous writes** | No human tap for side-effecting actions | High; only narrow allowlisted idempotent internal actions if ever | Probably skip for public messages, permissions, notices |

What "auto mode" definitely needs before building:
- **Trigger types**: schedule (T−24h), event (new escalation, new registration batch, activity edit), or manual "run automation".
- **Handoff envelope**: typed request, org/group scope, expiry, dedupe key, provenance, reply target.
- **Loop guards**: max hops, per-org daily action/token budget, no agent-to-agent ping-pong, kill switch.
- **Allowlist**: which actions can be proposed automatically; anything touching students/groups/org governance stays approval-gated.
- **Audit + receipts**: reuse `ai_approval_receipts` and run queue.

My recommendation: **don't build generic "agents talk freely" first.** Pick one concrete Level A/B scenario and build the trigger → handoff → approval-card path, then generalize only if a second scenario needs the same machinery.

## Suggested order

1. **Org memory + pre-event FAQ seeding** first — it makes every group assistant meaningfully smarter immediately and gives you reusable org-playbook memory that auto-mode triggers can draw on.
2. Then **one Level-A proactive trigger** (Readiness Radar or pre-publish FAQ seeding itself is already a template for it) and one **Level-B handoff** (escalation → organizer PA answer card).
3. Keep Team Mode, Event-Day Ops, etc. as separate later milestones.

If you want, I can draft a short M0-style design sketch comparing "org playbook vs materialized knowledge" and the FAQ-seeding contract/UX so the vision becomes concrete before we commit to a milestone.
