# Personal Assistant — Design (AI Engine v2)

**Date:** 23 December 2026
**Status:** Active V2 design (owner-locked 23 December 2026; extends V1 [Group Assistant Design](2026-12-13-group-assistant-design.md))
**Base branch:** `grp-ai-engine` (V1 complete across M1–M4b)
**Companion contracts & guides:**
- [Core AI-Tools & Personal Assistant V2 Contract](../contracts/core-ai-tools-v2.md)
- [AI Engine HTTP API & Messaging Metadata Contract](../contracts/engine-api.md) (Section 5 — V2 Personal DM, Proposals & Metadata v2)
- [V2 Architectural Decisions (ADR)](../decisions/v2-personal-assistant.md)
- [Parallel Frontend Implementation Guide (`cams-h5`)](../guides/frontend-v2-personal-assistant-guide.md)

---

## 1. Intent and Product Thesis

**V1** solved *organizer attention in group Q&A*: students get grounded answers in seconds, leader answers become knowledge automatically, conflicts surface cleanly, and leaders can draft private DM replies in one tap.

**V2** solves *organizer activity management and event-day operations*. Campusly is a full management app, and creating, configuring, cloning, editing, publishing, and running event-day attendance/volunteers currently requires navigating multiple forms and screens. In V2, every eligible organizer (**President**, **Acting President**, or **Admin**) gets their own private **Personal Assistant DM** where they manage their organization's activities through natural, multi-turn conversation paired with 1-tap approval cards.

**Example organizer requests V2 handles naturally:**
- *"Let's create an activity for a Python workshop next Friday 2–5pm at Engineering Hall B201, max 60 seats, waitlist 20, registration closes Thursday midnight."*
- *"Make a new activity like last semester's Code Sprint, just this time make it 120 seats, add CST and AI priority, and put it on Saturday 10–12."*
- *"Add two application questions: why they want to join (text) and their track (Web / AI / Systems)."*
- *"Actually change the start time to 2:30pm and extend registration by one day."*
- *"Show me the current attendance report for today's activities."*
- *"Create an attendance window from 2:00 to 2:30pm and make Krishna Roy, Arjun, and Sita volunteers for this session so they can show the attendance QR to students."*
- *"Make Krishna Roy and Sita volunteers for the first session of the upcoming hackathon."*

---

## 2. Scope, Non-Goals, and Anti-Goals

### 2.1 In Scope for V2

1. **Private per-organizer Personal Assistant DM:**
   - Dedicated 1:1 direct conversation (`human:<user_id> ↔ agent:pa-<user_id>`) per eligible organizer — **no shared personal assistant** identity, conversation, or context across organizers.
   - Eligible users in V2: active `PRESIDENT` (`is_acting=False`), active **Acting President** (`role=PRESIDENT, is_acting=True`), and platform `ADMIN`.
   - Thin Core `PermissionService` (`C6`) centralizing named powers so future delegated member permissions require changes only inside Core.
2. **Full Activity Lifecycle (excluding Team mode, Stamps, Certificates):**
   - **Inspect & Search:** list/search the organizer's organization activities across all statuses (`DRAFT`, `PUBLISHED`, `ACTIVE`, `COMPLETED`, `ARCHIVED`, `CANCELLED`), view full organizer configuration (including drafts, registration counts, waitlists, sessions, questionnaires, reviewer emails).
   - **Create & Fuzzy Clone:** create an activity + sessions in one atomic composite operation, either from scratch or by fuzzy-cloning any previous activity of the org and applying requested overrides.
   - **All supported V2 configurations:**
     - `title`, `description`, `category`, `type` (`GENERAL`, `COMPETITION`, `WORKSHOP`, `SEMINAR`, `VOLUNTEER`)
     - `entry_mode` (`REGISTERED`, `WALK_IN`; `registration_mode` stays `INDIVIDUAL`)
     - `sessions` (add, update, delete: `session_date`, `start_time`, `end_time`, `location`; auto-deriving activity `start_date`/`end_date`)
     - `registration_open`, `registration_close`, `max_participants`, `has_waitlist`, `waitlist_max`
     - `priority_departments` (`CST`, `IET`, `AI`, `EIE`, `OTHERS`) and `priority_academic_levels` (`BACHELOR`, `MASTER`, `PHD`)
     - `required_platform_for_competition` (`HACKERRANK`, `LEETCODE`, `CODEFORCES`, `CODECHEF`, `CUSTOM`)
     - `requires_approval`, `reviewer_emails`, and simple text/choice/boolean/url/number `questionnaire_schema` (`{ "questions": [...] }`)
     - `create_group` (optional toggle to auto-create and link a V1 activity group + assistant on publish; default `true`)
   - **Edit Drafted & Published Activities (`PATCH /activities/{id}` in Core):**
     - Full configuration editing on `DRAFT` activities.
     - Guarded live editing on `PUBLISHED`/`ACTIVE` activities (safe fields + Redis cache invalidation + V1 M4a conflict re-check trigger).
   - **Publish with Two-Button UX:**
     - Publish-ready creation proposals present **two explicit buttons**: **`Create & Publish`** and **`Save as Draft`**, each cryptographically bound inside Core's approval receipt (`C7`).
3. **Event-Day Operations:**
   - **Read-only attendance reports:** today's activities, named single activity, or multiple activities — returning registration counts, session completion breakdown, per-window scan counts/rates, active/expired status, and volunteer shift/scan status.
   - **Attendance windows:** create live (`is_live=true`, `duration_minutes`) or scheduled (`opens_at`, `closes_at`) windows in `STATIC_QR` or `VOLUNTEER` mode (respecting Core's session-boundary and non-overlap guardrails), plus extend, activate, and deactivate existing windows.
   - **Session volunteers:** search all university students by name or university ID, disambiguate ambiguous names via clickable quick-reply chips, assign or remove volunteers per session.
   - **Atomic bundled event-day proposals:** combine dependent ops in one confirmation card and one Core DB transaction (e.g., create `VOLUNTEER`-mode attendance window + assign students A, B, C as session volunteers).
4. **Multi-Turn Conversational Refinement:**
   - Organizers rarely get every parameter right on turn 1. The engine maintains an explicit active proposal state machine (`r1 → r2 → r3`) where read-only side questions never clobber an active draft, follow-up edits supersede prior revisions cleanly, and Core dry-run validation runs *before* posting any Proposal Card.

### 2.2 Explicit Non-Goals (Deferred to V3+)

- Team activity settings (`registration_mode=TEAM`, team sizes, team grace periods, max teams).
- Stamp rules, stamp issuance, and certificates.
- `VICE_PRESIDENT` permissions and org-member management / president-assigned granular member permissions (architected for via `C6`, not exposed in V2 UI/DB).
- Cross-group notices / multi-group announcements with multi-leader approvals.
- Organizer briefings, daily digests, and per-reader catch-up summaries.
- Cross-edition memory / automated "run it again" Q&A learning loop.
- Changes to frozen `campusly-messaging-engine` (Schema v6 / F8 stays untouched).

### 2.3 Anti-Goals (Failure Even If It "Works")

- **Silent writes:** an LLM response or chat message text ("ok go ahead") NEVER executes a Core write without an authenticated user tapping a decision button through Core.
- **Compromised engine write path:** AI Engine NEVER holds write credentials to Core. All `/ai-tools/v2/*` endpoints are strictly read-only or dry-run validation; Core executes mutations locally only after verifying the user's session, current `C6` permissions, and hashed `C7` receipt.
- **Wrong student assigned as volunteer:** ambiguous names NEVER silently pick a student; every volunteer assignment displays `Full Name · University ID · Department` for visual verification.
- **Timezone drift:** natural-language times like *"2–5pm"* or *"today"* never silently get interpreted as UTC.
- **Stale approval buttons:** superseded, cancelled, expired, or already-executed Proposal Cards never remain actionable or double-execute.

---

## 3. Identity, Permissions (`C6`), and Isolation

### 3.1 Per-Organizer Personal DM (`human:<user_id> ↔ agent:pa-<user_id>`)

- **Canonical `agent_sub`:** `pa-<user_id>` (matching `^[A-Za-z0-9._-]{1,128}$`).
- **Provisioning:** Lazy on first access via `POST /api/messaging/assistant/personal-dm`. Core checks `PermissionService.can(user, "personal_assistant.use")`:
  - If ineligible → returns `200 {"eligible": false, "conversation_id": null, "agent_sub": null, "orgs": []}` (H5 hides the Personal Assistant entry point cleanly).
  - If eligible → Core idempotently gets-or-creates the canonical Messaging `direct` conversation between `human:<user_id>` and `agent:pa-<user_id>` (zero Messaging changes; Schema v6 already enforces canonical `direct` pairs), persists the mapping in Core's `ai_personal_dms` table, and registers it with AI Engine (`PUT /v1/personal-dms/{user_id}`).
- **Hard isolation:** Messaging membership enforces that `agent:pa-<radha>` belongs **only** to Radha's DM and cannot read Krishna Roy's DM. AI Engine resolves `owner_user_id` strictly from trusted `LeasedDelivery.conversation_id` + `agent_sub` (`personal_dms` table), never from prompt or model output.
- **Role revocation:** If a president/acting president is later deactivated or replaced, Core's `PermissionService` immediately fails closed on every `/ai-tools/v2/*` user-scoped read, every proposal decision, and `POST /api/messaging/assistant/personal-dm` (returning `eligible: false` / `403`). AI Engine refuses to act when Core returns `403 permission_denied` and replies cleanly that organizer access is no longer active.

### 3.2 Thin `PermissionService` (`C6`) in Core

All V2 organizer routes and `/ai-tools/v2/*` checks go through one service: `PermissionService.can(session, user, power, org_id=..., resource=...)`.

| Power | V2 Grant Rule | Future V3 Extension |
| --- | --- | --- |
| `personal_assistant.use` | `ADMIN`, or active `OrganizationRole(role=PRESIDENT)` (real or acting) in ≥1 org | Any user granted ≥1 delegated org power |
| `activity.read_internal` | `ADMIN`, or active `PRESIDENT` (real/acting) of `org_id` | Org members with read/manage grant |
| `activity.create` | `ADMIN`, or active `PRESIDENT` (real/acting) of `org_id` | Delegated `activity.create` grant |
| `activity.edit` | `ADMIN`, or active `PRESIDENT` (real/acting) of `activity.org_id` | Delegated `activity.edit` grant |
| `activity.publish` | `ADMIN`, or active `PRESIDENT` (real/acting) of `activity.org_id` | Delegated `activity.publish` grant |
| `attendance.read_stats` | `ADMIN`, or active `PRESIDENT` (real/acting) of `activity.org_id` | Delegated `attendance.read_stats` / reviewer |
| `attendance.manage` | `ADMIN`, or active `PRESIDENT` (real/acting) of `activity.org_id` | Delegated `attendance.manage` grant |
| `volunteer.manage` | `ADMIN`, or active `PRESIDENT` (real/acting) of `activity.org_id` | Delegated `volunteer.manage` grant |

### 3.3 Multi-Org Organizers & Timezone Handling

- **Multi-org:** Every Personal DM run fetches the organizer's authorized organizations from Core (`GET /ai-tools/v2/users/{user_id}/context`).
  - If the user manages **1 org** (common case): auto-selected silently on every create/search.
  - If the user manages **2+ orgs**: infer from a named activity when unambiguous; for a new activity without an org specified, ask once with quick-reply org chips.
- **Timezone (`Asia/Shanghai` default):**
  - Core DB and APIs remain **strictly UTC** (`DateTime(timezone=True)`).
  - H5 converts UTC timestamps to **local display time** (`Asia/Shanghai`).
  - AI Engine parses natural-language relative phrases (*"today"*, *"tomorrow 2–5pm"*, *"Friday midnight"*) using configured `CAMPUSLY_AI_DEFAULT_TIMEZONE` (default `Asia/Shanghai`) and emits UTC ISO-8601 strings for all Core calls and Proposal payloads.

---

## 4. Multi-Turn Conversational UX & Proposal State Machine

### 4.1 Proposal Lifecycle (`r1 → r2 → r3`)

Each Personal DM has **at most one active editable proposal** (`status IN ('pending_approval', 'executing')`).

```mermaid
stateDiagram-v2
  [*] --> pending_approval: Create revision r1 (Core dry-run validated)
  pending_approval --> superseded: User requests changes (creates r2)
  pending_approval --> cancelled: User taps Cancel or says "scrap it"
  pending_approval --> expired: TTL elapsed (24h default)
  pending_approval --> executing: Core begins decision (locked)
  executing --> executed: Core TX commits + receipt recorded
  executing --> failed: Core validation / staleness / conflict error
  executing --> pending_approval: Transient pre-commit abort (retryable)
```

**Rules built for real multi-turn human chat:**
1. **Side questions never clobber an active proposal:** If revision `r1` is `pending_approval` and the organizer asks *"wait, how many people attended Code Sprint last year?"* or *"can walk-in have priority departments?"*, the assistant runs read-only tools and answers in chat while leaving `r1` untouched and actionable.
2. **Iterative refinement patches cleanly (`r1 → r2`):** When the organizer says *"change seats to 100 and move start time to 2:30pm"*, the assistant merges edits onto `r1`'s canonical action payload, runs Core dry-run validation, marks `r1` as `superseded` immediately, persists `r2` with a structured `changes_from_previous` diff list, and posts a new Proposal Card message.
3. **Pre-card Core dry-run validation:** Every proposal revision is validated by Core (`POST /ai-tools/v2/proposals/validate`) *before* the Proposal Card is posted. If Core reports field or domain errors (e.g., `requires_approval` combined with `priority_departments`, or attendance window starting >20 min before session start), the assistant explains the exact rule in chat and offers concrete fixes — never posting a broken Approve card.
4. **Switching topics:** If the organizer starts a brand-new unrelated mutation while `r1` is still `pending_approval` (e.g. *"actually create an attendance window for today's workshop"*), `r1` transitions cleanly to `superseded` (or `cancelled` when explicitly discarded) and the new proposal becomes active.
5. **Text never approves:** If the organizer types *"looks good, publish it"*, the assistant does NOT execute anything and replies concisely pointing to the button on the card above.
6. **Stale revision lock:** While Core executes a decision (`status = 'executing'`), incoming chat messages cannot supersede that revision; if the organizer taps Approve on an older revision `r1` after `r2` exists, Core rejects cleanly with `409 proposal_superseded`.

### 4.2 Two-Button Create & Publish UX

For `create_activity_bundle` proposals:
- **Publish-ready** (valid title, type, ≥1 valid session, passes Core publish dry-run):
  - `allowed_variants = ["publish", "draft"]`
  - Proposal Card displays **two buttons**: **`Create & Publish`** and **`Save as Draft`** (plus **`Cancel`**). The primary visual emphasis matches what the user asked for (`preferred_variant: "publish" | "draft"`).
- **Not yet publish-ready** (e.g. organizer explicitly wants a draft with no sessions yet):
  - `allowed_variants = ["draft"]`
  - Proposal Card displays **`Save as Draft`** (plus **`Cancel`**) and a concise note explaining what is still required before publishing (e.g., *"Add at least one session to publish"*).
- Core binds `chosen_variant` (`"draft"` or `"publish"`) directly into the `C7` receipt hash so an AI Engine bug can never escalate a `Save as Draft` click into a `Publish`.

### 4.3 Quick-Reply Disambiguation Chips

Whenever a fuzzy lookup returns multiple plausible matches — past activities for cloning, multiple sessions occurring today, multiple orgs, or multiple university students sharing a name — the assistant responds with a concise prompt and clickable `suggestions` chips (reusing V1's `cams-h5` chip UI), e.g.:
- `Krishna Roy · STU-2023-0012 · CST`
- `Krishna Murthi · STU-2022-0104 · AI`

Tapping a chip sends that unambiguous text back into the DM so the assistant immediately proceeds without extra typing.

---

## 5. Supported Operations and Domain Rules

### 5.1 Read-Only Operations (Instant Reply, No Approval Card)

| Capability | Core Source | Notes |
| --- | --- | --- |
| List / fuzzy-search org activities | `GET /ai-tools/v2/orgs/{org_id}/activities` | Searches across all statuses (`DRAFT`..`ARCHIVED`), date filters (`today`, date range, `upcoming`), title/category/description fuzzy match |
| Get full organizer activity detail | `GET /ai-tools/v2/activities/{activity_id}` | Full config (incl. `DRAFT`), sessions, registration/waitlist counts, questionnaire, reviewer emails, optimistic `version` token |
| Attendance report (session / activity / today) | `GET /ai-tools/v2/activities/{activity_id}/attendance-report` & `GET /ai-tools/v2/orgs/{org_id}/attendance-report` | Aggregate counts, completion breakdown (`completed_all`/`partial`/`none`), per-window scan counts & %, active/expired status, assigned volunteers + shift/scan stats. Optional window non-scanner summary when asked |
| Search university students | `GET /ai-tools/v2/students/search` | Uses Core's `VolunteerService.search_students` across all university students; returns `student_id`, `university_id`, `name`, `department`, `year` |

### 5.2 Write Operations (Proposal Card + Core `C7` Receipt + `C10` Idempotency)

All mutations are represented as an ordered list of **1 to 10 typed actions** executed atomically in **one Core PostgreSQL transaction**:

1. **`create_activity_bundle`** — Atomically creates a `DRAFT` activity + optional initial `sessions[]` (auto-computing `start_date`/`end_date` from sessions when omitted). When approved with `variant="publish"`, atomically publishes in the same transaction (and triggers V1 activity-group auto-creation when `create_group=true`, default `true`, using V1's existing non-blocking sync semantics).
   - Supports all V2 fields: `title`, `description`, `category`, `type`, `entry_mode` (`REGISTERED` | `WALK_IN`), `max_participants`, `has_waitlist`, `waitlist_max`, `registration_open`, `registration_close`, `priority_departments`, `priority_academic_levels`, `required_platform_for_competition`, `requires_approval`, `reviewer_emails`, `questionnaire_schema`, `sessions[]`, `create_group`.
   - Clone workflow uses the same action (`cloned_from_activity_id` metadata recorded on the proposal for clear UI attribution: *"Based on Code Sprint 2025"*).
2. **`update_activity`** (backed by new Core `PATCH /api/activities/{activity_id}`):
   - **`DRAFT`:** allows updating all supported V2 fields freely; enforces Core mutual-exclusion invariants (`WALK_IN` cannot have capacity/waitlist/approval/questionnaire/priority; `requires_approval` / `questionnaire_schema` cannot combine with `priority_*`; `registration_open < registration_close`).
   - **`PUBLISHED` / `ACTIVE`:** allows safe live edits only:
     - Allowed: `title`, `description`, `category`, `registration_close` (extending or shortening while still in the future), `max_participants` (cannot be reduced below current active registration count; `null` = unlimited), `has_waitlist` / `waitlist_max`, `reviewer_emails`, `required_platform_for_competition` (only if 0 registrations exist).
     - Blocked with clear `400` validation errors: changing `entry_mode`, changing `type`, lowering `max_participants` below existing registrations, mutating `requires_approval` / `questionnaire_schema` / `priority_*` after registration has opened or registrations exist, editing `COMPLETED`/`CANCELLED`/`ARCHIVED` activities.
   - Side effects on `PUBLISHED`/`ACTIVE` commit: invalidates Core Redis caches (`activity:{id}:details`, `activity:{id}:warmed`) and fires V1's non-blocking `notify_activity_updated` conflict re-check.
3. **`publish_activity`** — Publishes an existing `DRAFT` activity (validates ≥1 session, warms Redis cache, optionally provisions V1 activity group when `create_group=true`, fires `notify_activity_updated`).
4. **`add_session` / `update_session` / `delete_session`** — Manage future sessions on a `DRAFT` or `PUBLISHED`/`ACTIVE` activity (auto-syncing `activity.start_date`/`end_date`, invalidating Redis cache, and firing `notify_activity_updated`).
5. **`create_attendance_window`** — Creates a live (`is_live=true`, `duration_minutes` 1–60) or scheduled (`opens_at`, `closes_at`) window in `STATIC_QR` or `VOLUNTEER` mode, validated against Core's `[session_start - 20m, session_end]` and non-overlap guardrails. Smart inference: defaults to `VOLUNTEER` when volunteers are requested in the same turn, already assigned for the session, or `entry_mode == WALK_IN`; always shown explicitly on the Proposal Card.
6. **`extend_attendance_window` / `activate_attendance_window` / `deactivate_attendance_window`** — Manage existing windows on an activity session.
7. **`assign_session_volunteers` / `remove_session_volunteer`** — Assign (1–50 `student_ids`, idempotent if already assigned) or remove session volunteers. Every candidate is hydrated with `name`, `university_id`, and `department` on the Proposal Card.

**Bundled example:** *"Create attendance window 2:00–2:30pm and make A, B, C volunteers for this session so they can show the attendance QR"* produces one Proposal Card with two ordered actions:
`[create_attendance_window(mode="VOLUNTEER", ...), assign_session_volunteers(student_ids=[...])]` — executed in one Core DB transaction.

---

## 6. Architecture, Ownership, and Security Boundaries

```mermaid
flowchart LR
  H5[cams-h5 Personal DM] -- "user session:\nGET/POST /api/messaging/assistant/proposals/*" --> Core
  H5 -- "human messaging+jwt" --> MSG[Messaging v6 / F8]
  Core -- "provision direct DM\n(human:u <-> agent:pa-u)" --> MSG
  MSG -- "F8 durable events\n(per agent:pa-u)" --> AIIN[AI Engine F8 Intake]
  AIIN --> AIDB[(AI PostgreSQL:\npersonal_dms, proposals,\nproposal_revisions, runs)]
  AIDB --> W[AI Engine Workers\nPersonal Assistant Agent]
  W -- "READ-ONLY + VALIDATE\nAI->Core JWT /ai-tools/v2/*" --> Core
  W -- "agent:pa-u messaging+jwt\nmetadata v2 pointer + fallback" --> MSG
  Core -- "Core->AI JWT:\nbegin-decision / finalize-decision\n& GET /v1/proposals/{id}" --> AIAPI[AI Engine API]
  Core -- "Atomic local TX:\nai_approval_receipts +\nbusiness mutations" --> COREDB[(Core PostgreSQL)]
```

### 6.1 Unbreakable Write Boundary (Why Core Executes Directly on User Tap)

Unlike naive `Core → AI → Core` loops:
1. **AI Engine has zero write scopes on Core.** `/ai-tools/v2/*` is strictly **read-only + dry-run validation**. Even a fully compromised LLM or AI Engine cannot write to Core's database.
2. **3-step receipt-verified execution on user tap:**
   - **Step 1 (`Core → AI: POST /v1/proposals/{id}/begin-decision`):** Verifies `owner_user_id == actor_id`, exact `revision`, `status == 'pending_approval'`, `variant in allowed_variants`, not expired; locks the proposal into `executing` so concurrent chat messages cannot supersede it; returns canonical `{ org_id, actions, content_hash, expected_versions }`.
   - **Step 2 (Core single PostgreSQL transaction):** Recomputes canonical `content_hash`, verifies `PermissionService.can(...)` (`C6`) for every action, checks optimistic `expected_versions`, inserts `ai_approval_receipts` (`UNIQUE (proposal_id, revision, user_id)` with `idempotency_key = f"{proposal_id}:{revision}:{variant}"`), executes all actions atomically, persists `execution_result`, and commits.
   - **Step 3 (`Core → AI: POST /v1/proposals/{id}/finalize-decision`):** Marks the proposal `executed` (or `failed` / reverts to `pending_approval` on transient pre-commit failure) and enqueues a concise confirmation message in the Personal DM with deep-link metadata (`"Created & published Code Sprint 2026"` → Open Activity).
3. **Crash / outage resilience:** If Step 3 fails because AI Engine is temporarily unreachable, Core ALREADY committed the authoritative `ai_approval_receipts` row. Core returns `200` to H5 with receipt-overlaid `ProposalOut`, overlays receipt truth on subsequent `GET /api/messaging/assistant/proposals/{id}` reads (so stale Approve buttons never appear), and reconciles unsynced receipts in Core's APScheduler sweep (same pattern as M4a's `sweep_unsynced_assistant_groups`).

### 6.2 Compact Messaging `metadata` v2 + Live Card Hydration

Messaging Schema v6 enforces a strict **4,096-byte** JSON metadata cap. Because multi-session blueprints with questionnaires can easily exceed 4 KB:
- The Messaging message carries only a compact `metadata` (`v: 2`, `< 1.5 KB`) containing `kind` (`"proposal"` | `"report"` | `"reply"`), `proposalId`, `revision`, short `headline`/`summary`, `suggestions` chips, and plain-text `text` fallback.
- `cams-h5` renders `kind === "proposal"` cards by fetching live state from `GET /api/messaging/assistant/proposals/{proposalId}` (also refreshed on pull-to-refresh or after tapping a button), guaranteeing live status transitions (`pending_approval` → `superseded` / `executed` / `cancelled` / `expired`) even though Messaging messages are immutable.

### 6.3 Concurrent Multi-Principal F8 Consumer

V1's `F8Consumer.consume_all` iterates sequentially across `org-<id>-assistant` principals. With per-organizer `pa-<user_id>` principals:
- `F8Consumer` runs bounded concurrent consumption (`asyncio.Semaphore`, e.g., concurrency 16) across both `groups.agent_sub` and `personal_dms.agent_sub`.
- Preserves all M4a `410 cursor_expired` zero-gap recovery guarantees (`needs_resync` gating, strict pre-reset resync, post-reset catch-up) on `personal_dms` as well as `groups`.
- Personal DM `runs` serialize per `personal_dm_id` (`FOR UPDATE SKIP LOCKED`, short coalescing window ~0.8s for complete prompts / ~2.5s for fragments so rapid multi-bubble organizer messages coalesce into one clean agent turn).

### 6.4 Retention & Privacy

- Personal DM text is never logged; logs record only low-cardinality categories, proposal IDs, action kinds, and outcomes.
- Retention sweep extends to terminal `personal_dm` runs and expired/closed proposals beyond the configured retention window (preserving `ai_approval_receipts` in Core as the permanent business audit log).

---

## 7. Parallel Delivery Milestones

Contract freeze in **V2-M0** unlocks **parallel frontend and backend execution** with zero rework:

| Milestone | Repo(s) | Deliverable | Unlocks / Dependencies |
| --- | --- | --- | --- |
| **V2-M0** | `campusly-ai-engine` (docs only) | Formal V2 design spec, frozen [core-ai-tools-v2.md](../contracts/core-ai-tools-v2.md), updated [engine-api.md](../contracts/engine-api.md), [v2-personal-assistant.md](../decisions/v2-personal-assistant.md), and [frontend-v2-personal-assistant-guide.md](../guides/frontend-v2-personal-assistant-guide.md) with mock fixtures | **Unlocks V2-M1 and V2-UI in parallel** |
| **V2-UI** *(parallel)* | `cams-h5` | Personal Assistant DM entry in inbox/tabs (presidents only), live Proposal Card component (blueprint, diff view, two-button `Create & Publish` / `Save as Draft`, bundled attendance+volunteer card, `Open Activity` deep-link), attendance report card, disambiguation chips, full mock mode (`data/mock/`) + live `chat.api.ts` / `chat.repository.api.ts` wiring + unit tests | Depends only on **V2-M0** |
| **V2-M1** | `Campusly-Core` | `C6` `PermissionService`, new `PATCH /api/activities/{id}` (safe `DRAFT` & `PUBLISHED` edits), `ai_personal_dms` & `ai_approval_receipts` (`C7`) migrations, atomic transactional action executor + `C10` idempotency + dry-run validator, user-scoped `/ai-tools/v2/*` (all read + validate endpoints), `pa-<user_id>` Messaging credential minting, H5 proxy endpoints (`/api/messaging/assistant/personal-dm`, `/proposals/*`), receipt reconciliation sweep, real-Postgres + concurrency tests | Depends on **V2-M0** |
| **V2-M2** | `campusly-ai-engine` | Append-only migration `0004_v2_personal_assistant` (`personal_dms`, `proposals`, `proposal_revisions`, extended `runs`), concurrent multi-principal F8 intake + `410` recovery for DMs, multi-turn Personal Assistant agent (activity create/clone/edit/publish + attendance reports + windows + volunteer search/disambiguation/bundling), deterministic proposal/metadata v2 validators, Core→AI `/v1/personal-dms/*` & `/v1/proposals/*` routes, real-Postgres + fake-model tests + inter-process Core conformance | Depends on **V2-M0** (and **V2-M1** for live conformance) |
| **V2-M3** | All 4 repos (read-only Messaging) | Switch `cams-h5` to live API against 4-repo Docker Compose stack, live E2E script covering multi-turn create/clone/edit/publish + attendance report + bundled volunteer window + role revocation + staleness conflict + real LLM smoke, verification evidence, and milestone tags | Depends on **V2-UI + V2-M1 + V2-M2** |

---

## 8. Verification & Acceptance Criteria

- **Deterministic offline verification:** Every action schema, Core dry-run rule, `DRAFT` vs `PUBLISHED` edit guardrail, `C6` permission denial (including role revocation mid-proposal), `C7` receipt hash & variant mismatch (`draft` vs `publish`), `C10` concurrent double-tap idempotency, optimistic staleness conflict, multi-turn side-question preservation, revision supersession, ambiguous volunteer disambiguation, timezone parsing (`Asia/Shanghai` → UTC), and Messaging 4KB `metadata` v2 bounds tested against real PostgreSQL with deterministic fake models.
- **Live LLM & 4-repo E2E (opt-in):** Real OpenCode Go / configured OpenAI-compatible model end-to-end across `Campusly-Core` + `campusly-messaging-engine` + `campusly-ai-engine` + `cams-h5` exercising all organizer prompts from §1.

---

## 9. Recorded Owner Decisions (23 December 2026)

- **Product focus:** Personal Assistant DM for creating, configuring, publishing, and maintaining activities + core event-day ops (attendance reports, attendance windows, session volunteers).
- **No shared personal assistant:** Every eligible organizer gets their own private 1:1 DM with a dedicated per-organizer `agent` principal (`pa-<user_id>`).
- **Eligibility & future permissions:** Active `PRESIDENT` (real + acting) and `ADMIN` only in V2 (`VICE_PRESIDENT` and org-member management skipped for V2), backed by a clean `PermissionService` (`C6`) in Core so delegated member permissions plug in smoothly later.
- **Activity configs:** All supported individual/walk-in configs including simple text/choice `questionnaire_schema`, priority departments/levels, competition platform, `requires_approval`/`reviewer_emails`, and auto-group toggle — explicitly ignoring Team mode, stamp rules, and certificates.
- **Core activity editing:** Add proper `DRAFT` and guarded `PUBLISHED` activity editing (`PATCH /activities/{id}`) in Core.
- **Two-button create/publish UX:** Publish-ready creation cards offer both **`Create & Publish`** and **`Save as Draft`**.
- **Volunteer search:** Search all university students in V2 (matching Core's existing `/students/search`), ranking org members first only once org-member support is added later.
- **Timezone:** Core remains UTC, H5 displays local time (`Asia/Shanghai`), AI Engine parses natural-language relative times using campus timezone `Asia/Shanghai`.
- **Multi-turn iterative chat:** Support natural multi-turn refinement, side questions without losing active drafts, and fuzzy activity cloning.
- **Parallel frontend development:** Freeze H5 ↔ Core & `metadata` v2 contracts + mock fixtures in V2-M0 so the frontend teammate can build V2-UI in parallel against `cams-h5`'s existing mock repository.
