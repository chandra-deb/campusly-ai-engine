# Post-V2 Brainstorm & Architectural Direction (2026-12-25)

> **Status:** Working brainstorm & architectural reference (uncommitted draft — branch off `development` before formalizing into a V3-M0 contract/spec).
> **Scope:** Cross-repository roadmap synthesis across `campusly-ai-engine`, `CAMS` (Core), `cams-h5`, and `campusly-messaging` (`f8-verified`, Schema v6).

---

## 0. Current Priorities (Owner Direction, 2026-12-25)

- **Active Focus:** **Track 2 (Organizer Superpowers & Org Delegation)** + small high-impact UX/correctness polish.
- **Explicitly Dropped / Deferred for Now:**
  - **Stamp rules & Certificates** — not needed right now.
  - **Heavy multi-user scalability infra** (multi-pod worker sharding, distributed metrics, F8b shared/app-scoped consumer migration, per-org token budgets) — user count is still small; preserved in [Section 4](#4-deferred-for-later-scale-heavy-robustness--track-1-full-backlog) so nothing is forgotten when traffic grows.
- **Key Architecture Decisions Taking Shape:**
  1. **Flexible 2-tier Org Model (No `VICE_PRESIDENT`):** `PRESIDENT` (+ optional `Acting President`s) and Org `MEMBER`s with **dynamic, configurable capability/power grants** (+ optional cosmetic display titles). If a higher governance tier (e.g., Faculty Advisor / Student Affairs) is ever needed later, it sits cleanly above `PRESIDENT`.
  2. **Revive Team Mode UI** from `cams-h5` remote branch `origin/feature/team-registration` (`de7c709`, 14 commits) and unlock Team Mode in AI V3.
  3. **Zero `campusly-messaging` Schema v6 changes required** for any item in Track 2, Track 3, or Track 4 (external media refs fit in bounded 4 KiB metadata; proactive messages use `Send` + `client_key` idempotency; progress/streaming runs out-of-band via Core/AI Engine).

### Quick V2 Loose Ends to Track
- ~~`cams-h5/.env.production` `VITE_CHAT_DATA_SOURCE=api`~~ — **Fixed** on `cams-h5` `development` via PR #89 (`9d4fbee`).
- `campusly-ai-engine/docs/engineering/roadmap.md` still labels `V2-M2` unmerged and `V2-M3` (`v2-verified` tag + 4-repo live E2E + real LLM smoke) proposed.
- Existing `cams-h5` worktrees/branches worth checking before starting new UI work: `origin/feature/team-registration` (`de7c709`, 13 commits from Nov 13), `feat/messaging-voice-input` (`ef8a786`), `feat/pa-proposal-compact` / `glance` / `receipt`, `feat/multiple-acting-presidents-ui`.

---

## 1. Deep Architecture Guide: Flexible Org Hierarchy & Dynamic Power Grants

### Why the 2-Tier + Power-Grant Model Is Better Than Fixed Ranks
Different student clubs have completely different structures (VP/Secretary vs. Tech/Media/Logistics leads vs. flat teams). Hardcoding `VICE_PRESIDENT` or `OFFICER` forces fake hierarchy buckets that never fit real clubs.

`CAMS` has a useful starting point, **but requires an explicit refactor (not a 2-method drop-in)**:
- `app/services/permission_service.py` (`C6`) uses named power strings, **however** `can()` (`:111-134`) validates against hardcoded `_ALL_V2_POWERS_SET` and special-cases `POWER_PERSONAL_ASSISTANT_USE` by directly querying `OrganizationRole.role == PRESIDENT` (bypassing `_resolve_user_org_powers`), and `list_authorized_organizations()` only returns `PRESIDENT` rows with `role: Literal["PRESIDENT", "ADMIN"]`. All four (`can()`, `_resolve_user_org_powers()`, `list_authorized_organizations()`, and `AuthorizedOrgContext.role`) must be refactored together.
- `app/models/organization_role.py` already has `PRESIDENT` (`is_acting=False/True`) and `MEMBER`, plus legacy `VICE_PRESIDENT` (still referenced in `organization_service.py:28` and `messaging_service.py:106,136` ranking). Existing active `VICE_PRESIDENT` rows need an explicit data migration (e.g., convert to `MEMBER` + `display_title="Vice President"` + optional preset grant) so existing VPs don't silently lose status.
- `app/services/member_invite_service.py` (`check_org_membership`) already treats any active `OrganizationRole` as an org member — so adding Org Member management immediately activates real **Member Invite Priority** too.

### Clean Target Model

```text
[Future Optional Top Tier: Faculty Advisor / Super-Org Governance]   (slots above President later)
         │
         ▼
  PRESIDENT (1 real head per org)
    ├── Full operational authority (inherits all current & future org powers)
    ├── SOLE governance authority: appoint/revoke Acting Presidents, add/remove Org Members,
    │   and grant/revoke Member Power Grants
         │
         ├── Acting President (role=PRESIDENT, is_acting=True)
         │     • Automatically inherits all current & future OPERATIONAL org powers
         │     • Does NOT manage membership, power grants, or other Acting Presidents
         │       (real-President-only governance default; prevents delegation cascade risk)
         │     • Note: `OrganizationRole` currently has no `expires_at`; acting-president
         │       time expiry is a separate schema + enforcement task, not bundled by default
         │
         └── Org MEMBER (role=MEMBER, optional cosmetic `display_title`, e.g. "Media Lead", "Ops")
               • Cosmetic title has ZERO permission meaning
               • Holds 0..N explicit Power Grants from `organization_power_grants` (optional `expires_at`)
               • Automatically gets Member Invite Priority
               • 0 powers  → regular club member (no Personal Assistant DM)
               • ≥1 powers → unlocks Scoped Personal Assistant DM (filtered per held power)
```

### Six Guardrails to Keep It Simple & Safe

1. **Central `POWER_CATALOG` + UX Presets (don't show presidents 20 raw checkboxes):**
   - **Backend stores atomic power strings** in `organization_power_grants` (keeping `organization_roles` intact so revoking Acting President never wipes a member's underlying `MEMBER` grants).
   - **Future-proof by design:** When a new feature ships in V4/V5, add one entry to `POWER_CATALOG` in Core (`id`, `category`, `label`, `description`, `implies`, `preset_tags`, `risk_level`). Zero schema migrations needed!
   - **Fail-closed on new powers:** New operational powers are automatically granted to `PRESIDENT` / `Acting President`, **never** automatically granted to existing regular `MEMBER`s until explicitly assigned.
   - **President UI & AI Chat use 4 plain-English Presets** (with expandable "Customize powers"):
     - **Event Ops:** `attendance.manage`, `attendance.read_stats`, `volunteer.manage`, `special_check.manage`
     - **Applications & Roster:** `registration.read`, `registration.review`
     - **Activity Drafter:** `activity.create`, `activity.edit` *(can draft/tweak, cannot publish!)*
     - **Event Manager:** Activity Drafter + `activity.publish`, `group_notice.send`, `team.manage`
     - **Full Deputy:** Promote to `Acting President` (real President only).

2. **Governance & Audit Discipline (Real President Only by Default):**
   - **Real President only** for adding/removing Org Members, changing power grants, and appointing/revoking Acting Presidents. Acting Presidents inherit operational powers only (unless explicitly opted in later with audit/approval).
   - Every grant/revoke records `granted_by`, `granted_at`, `revoked_by`, `revoked_at`, optional `expires_at` (enforced inside `PermissionService` + optional cleanup sweep), surfaced as a visible **Activity / Change History** section in the `Org Team` screen.
   - **Mid-flight revocation:** Core re-checks per-action `PermissionService.require(...)` at both dry-run and execution (`decide_proposal`), so revoking a power immediately blocks pending proposals (`403 forbidden` card state).

3. **Implied Dependencies, Single Auth Source of Truth & `reviewer_emails` Coexistence:**
   - **Implied dependencies in `POWER_CATALOG`:** any write power implies `activity.read_internal`; `≥ 1` delegated power implies `personal_assistant.use`; `registration.review` implies `registration.read`; `attendance.manage` implies `attendance.read_stats`.
   - **Full auth-drift scope (non-trivial multi-route refactor):** Direct `OrganizationRole.role == PRESIDENT` queries currently live across `dependencies/activities.py`, `dependencies/attendance.py`, `dependencies/auth.py`, `services/ai_assistant_service.py` (including V1's president-or-activity-creator rule), and `endpoints/organizations.py`. Migrate these route families onto `PermissionService.can(...)` in dedicated slices so H5 pages and AI V2 never disagree.
   - **`reviewer_emails` coexistence rule:** Additive union (`PermissionService.can(user, "registration.review", org_id=activity.org_id)` **OR** `user.email in activity.reviewer_emails`). Org members use org-level `registration.review` grants; `reviewer_emails` remains strictly for per-activity external/guest reviewers (and does **not** grant org-wide powers or Personal Assistant access).

4. **Group Assistant Alignment — Core as Source of Truth (NO Role Sync Drift):**
   - Do **not** mirror Core org powers into Messaging `manager` roles (two-way sync creates revocation drift and outbox complexity).
   - Instead, keep **Core as the single source of truth** on Leader Panel proxy routes and `post_group_notice`: authorize if caller is a Messaging group `manager` **OR** holds `group_assistant.manage` / `group_notice.send` via Core `PermissionService` for the group's owning org. Revoking the power in Core takes effect immediately!

5. **Scoped Personal Assistant Is Explicit Engineering Work (Not Automatic):**
   - Requires: (a) refactored Core `PermissionService` + `pa-<user_id>` credential minting for powered `MEMBER`s, (b) deterministic per-power tool & action filtering inside `campusly-ai-engine` (`_ScopedPersonalTools` + `personal_validation.py` — today `personal_dm_run.py:262` only checks `attendance.read_stats` for prefetch!), (c) dynamic starter chips & prompt capabilities tailored to a member who may hold only 1–2 powers (e.g., only `registration.review`), and (d) explicit refusal guidance when asking for ungranted actions.

6. **Stay Org-Scoped First — Say NO to Per-Activity RBAC (For Now):**
   - Keep grants org-scoped (`org_id + student_id + power + optional expires_at`). Do not build per-activity grant matrices on day 1; keep `reviewer_emails` for rare one-off per-activity external guests.
   - *Future bonus:* **"Draft & Submit to President"** — a member with `activity.create` (no `activity.publish`) drafts an activity and submits a 1-tap publish approval request to the President's Personal DM.

### Schema & Migration Plan (`CAMS` Append-Only Migration)
- Keep `organization_roles` (`PRESIDENT` + `MEMBER`). Explicitly migrate any active `VICE_PRESIDENT` rows → `MEMBER` with `display_title="Vice President"` (plus optional starter preset) and remove `VICE_PRESIDENT` ranking branches in `messaging_service.py:106,136` while leaving the Postgres enum value intact for backward safety.
- Add optional nullable `display_title VARCHAR(64)` on `organization_roles` (purely cosmetic) + partial unique index preventing duplicate active `(org_id, student_id, role, is_acting)` rows.
- New table `organization_power_grants`:
  - `id`, `org_id`, `student_id`, `power VARCHAR(64)`, `granted_by` (FK `users.id`), `granted_at`, `expires_at` (nullable, enforced in `PermissionService` queries), `revoked_by` (nullable), `revoked_at` (nullable).
  - Partial unique index on `(org_id, student_id, power) WHERE revoked_at IS NULL`.
- Widen V2 schema `role` literals from `Literal["PRESIDENT", "ADMIN"]` to `Literal["PRESIDENT", "MEMBER", "ADMIN"]`, and expose `POWER_CATALOG` via Core API so H5 and AI Engine dynamically render newly registered powers.

---

## 2. Track 2 Deep-Dive — Organizer Command Center (Active Build Focus)

*(Stamps & Certificates excluded per owner direction.)*

### 2A. Org Team & Delegation Management (Split Cleanly Into M1a + M1b)
- **V3-M1a (Thin Core Foundation):** Migration (`organization_power_grants`, `display_title`, legacy `VICE_PRESIDENT` migration), `POWER_CATALOG`, full `PermissionService` refactor (`can()`, `_resolve_user_org_powers()`, `list_authorized_organizations()`, `role` literal widening), real-President-only Org Member & Power CRUD endpoints + audit history, unit/concurrency tests.
- **V3-M1b (Scoped Personal Assistant + H5 Org Team + V2 Route Alignment):**
  - Migrate existing V2-covered H5 routes (`activities`, `sessions`, `attendance`, `volunteers`) onto `PermissionService` so H5 deep-links never 403 for delegated members.
  - AI Engine deterministic per-power tool/action filtering + dynamic starter chips + Personal DM provisioning for powered `MEMBER`s.
  - `cams-h5` `Org Team` screen (real President manages members, cosmetic titles, presets/custom powers, visible grant change history, plus existing Acting Presidents).
  - *(Conversational delegation in Personal DM — `add_org_member`, `update_org_member_powers` — can land right after M1b once the CRUD & audit foundation is proven!)*

### 2B. Application Review & Smart Triage Copilot *(Highest Weekly Time-Saver)*
- **Current pain:** `cams-h5/src/modules/shared/pages/activity-registrations.vue` is strictly one-by-one modal review; Core already holds full `questionnaire_schema`, answers, department/level, and prior attendance, but AI has zero access.
- **Core & AI Engine Guardrails (Critical):**
  - Powers: `registration.read`, `registration.review` (additive union with `reviewer_emails` for external guests).
  - Read tool: `list_activity_applications(activity_id, status=PENDING, limit<=25, cursor)` — **bounded batch size** so LLM context stays tight; every student questionnaire answer MUST be wrapped in `<untrusted>` framing (prompt-injection defense!).
  - **Real Core Batch Review Endpoint:** `batch_review_registrations(activity_id, decisions: [{registration_id, decision: APPROVE|REJECT|WAITLIST, reason?}])` — atomic or deterministic per-item validation, idempotency, capacity & waitlist recomputation, explicit waitlist-policy check (never blindly waitlisting when `has_waitlist=False` or capacity is violated), and deferred/controlled student notification dispatch!
- **UX Polish:**
  - Proposal card groups decisions into **Approve (N) / Waitlist (M) / Reject (K)** with a 1-line rationale per applicant, notification-impact summary (*"Will notify 18 approved, 6 waitlisted, 2 rejected"*), expandable list, and `r1 -> r2` refinement.
  - Optional follow-up actions: `cancel_registration`, manual `promote_waitlist`.

### 2C. Bridge V2 Personal Assistant ↔ V1 Group Assistant (Close the Loop)
- **Current pain:** Personal Assistant and Group Assistant are siloed; live leader escalation alerts are still stubbed (`TODO(F8)` in `cams-h5/src/modules/chat/data/api/chat.repository.api.ts:3526-3533`).
- **Core & AI Engine:**
  - Powers: `group_notice.send`, `group_assistant.manage`.
  - **Post-Change Group Notice (`post_group_notice`):** Immediately after approving a venue/time/capacity edit in Personal DM, confirmation offers 1-tap chip *"Post update to linked activity group?"* → drafts clean announcement → posts to group AND optionally records it in Group Assistant knowledge so the bot instantly reflects the change.
  - **Unified Escalation & Conflict Inbox in Personal DM:**
    - Read tool: `list_org_escalations(org_id)` (open questions + unresolved conflicts across all org groups).
    - Proposal action: `resolve_group_escalation(group_id, escalation_id, reply_text, save_to_knowledge=True)` & `resolve_group_conflict(...)`.
    - Organizer clears unanswered student questions across 5 groups from one DM without bouncing across Leader Panels.

### 2D. Live Event-Day Ops, Special Checks, Roster/Export, Blocks & Activity Lifecycle
- **Live Event-Day Ops (`attendance.manage`, `special_check.manage`):**
  - **Live Pulse:** Enhanced `get_activity_attendance_report` exposing volunteer shift status (who started shift vs. not yet), scan velocity, and complete unscanned count (`total_unscanned` + truncation flag — fixing the silent cap-at-50 bug in `ai_tools_v2_service.py:551-572`).
  - **Manual Attendance Fix (`mark_attendance_manual`):** Lets an authorized organizer mark a student present for a session/window with a mandatory reason (QR/camera failure) without needing to assign themselves as an on-shift volunteer.
  - **Special Checks via Chat:** `create_special_check_window`, `toggle_special_check_window`, `bulk_mark_special_check` (paste names/student IDs from WeChat/Excel → works cleanly on **Android & H5**, bypassing the H5-only DOM `<input type="file">` limitation in `president-special-checks.vue:381-393`).
  - **On-Demand Exports:** Add signed CSV/XLSX export endpoint in Core (`export.read`); assistant replies with a one-tap download/share card.
- **No-Show & Student Blocks (`block.manage`):**
  - Read tool: `list_org_blocks(org_id)` + `list_repeat_no_shows(org_id, min_no_shows=2)`.
  - Proposal actions: `create_org_block`, `unblock_student` (replaces the 3-step block wizard across 4 screens).
- **Activity Lifecycle & True Clone:**
  - Guarded `cancel_activity` / `complete_activity` actions (under `activity.publish` or `activity.manage_lifecycle`).
  - Real server-side activity clone helper in Core so `cloned_from_activity_id` doesn't rely on the LLM manually re-emitting every config field.

### 2E. Revive Team Mode UI & Unlock Team Mode in AI
- **Frontend revival (`cams-h5`):**
  - Source branch found: **`origin/feature/team-registration`** (`de7c709`, **13 commits ahead of `development`**, last touched **Nov 13, 2026** vs. Dec 25 `development`) containing `team-registration-manager`, `team-registration-panel`, team mode settings, president registrations team display, student team workspace, and team API/models.
  - **Revival approach:** Audit diff and cleanly port components onto a fresh branch off `development` (do **not** raw-merge a 6-week-diverged branch) and verify with `npm run type-check && npm test && npm run test:push` (`cross-platform-guardrails.test.mjs`, `android-compat.test.mjs`).
- **AI Engine & Core (`team.manage` — full audit, NOT a one-line unblock):**
  - Audit and update **all 10+ TEAM checks and hardcoded `registration_mode="INDIVIDUAL"` sites** in `CAMS/app/services/personal_assistant_executor.py` (`:369`, `:700`, `:728`, `:846`, `:915`, `:999`, `:1108`, `:1963`, `:2125`, `:2201`, `:2305`, `:2422`) plus team schema validation (`team_size_min/max`, `max_teams`, `max_waitlisted_teams`, `team_grace_seconds`, mandatory team `Idempotency-Key` & audit events).
  - Read tool: `get_activity_teams(activity_id)` (complete teams, incomplete teams nearing grace-period deadline, team roster/status).
  - Proposals: create/update team-mode activities, `correct_team_schedule`, `cancel_team_activity`, and group reminder to incomplete teams.

### 2F. High-Leverage UX & Quick Correctness Polish (Small Effort, Big Feel)
Even without heavy scaling work, these small fixes dramatically improve daily feel:
1. **Contextual `✦ Ask Assistant` Entry Points in `cams-h5`:** Add buttons on President Dashboard, Manage Activity (*"Edit with Assistant"* immediately fills the missing manual Edit Activity screen!), Registrations (*"Triage pending applicants"*), and Roster (*"Check missing students"*), opening Personal DM with pre-bound `{ activity_id, session_id }` context.
2. **Parallelize `_prefetch_today_activities`:** Replace up to 10 sequential HTTP calls in `personal_dm_run.py:252-345` with `asyncio.gather` (or a single Core `/today-snapshot` endpoint) — immediate 3–5× latency win per DM turn.
3. **Bilingual Chinese/English Time Parsing (`Asia/Shanghai`):** Add CJK phrases (`今天/明天/后天/下周五/下午2点到5点`), slash dates (`2026/12/28`), and campus-hours disambiguation so bare `2-5` doesn't silently parse as `02:00–05:00` AM.
4. **Fix Stuck Frontend States:** Extend/refresh the 20s typing indicator in `room.vue:149,608-620` (with optional SSE stage updates: *"Checking sessions…" → "Validating draft…"*) and add status polling while a proposal card is in `executing`.
5. **Tighten Quick Correctness & Security Guards:**
   - Close volunteer guessed-ID hole in `personal_validation.py:159-234` (require every assigned `student_id` to trace to `search_students` or existing roster).
   - Verify `cloned_from_activity_id` belongs to an authorized org.
   - Require `X-Campusly-Actor-Id` on `GET /ai-tools/v2/users/{user_id}/context`.
   - Normalize case-insensitive `</untrusted>` tags and wrap user/Core-authored activity descriptions & questionnaires in untrusted delimiters.
   - Reclaim stale `executing` proposals every 60s instead of waiting up to 1 hour in `sweep_retention`.

---

## 3. Track 3 & Track 4 — Proactive Copilot & Multimodal Leaps (Future V4)

### Track 3 — Proactive Autopilot (Scheduled Checks via APScheduler + AI Worker)
1. **Pre-Event Readiness Radar (T−24h and T−1h):** Automatically detects footguns before disaster (*still `DRAFT` 24h out, `VOLUNTEER` check-in mode with 0 volunteers assigned, no check-in window scheduled, unreviewed applications before close*) and sends a 1-tap **"Fix Readiness Issues" Proposal Card** in Personal DM.
2. **Morning Organizer Digest (opt-in, quiet on empty days):** Concise 08:30 card listing today's sessions, pending applications, unanswered group escalations, and incomplete teams — each with a 1-tap action chip.
3. **Post-Event Wrap-Up & Editable Org Playbooks (Structured Memory):** 1 hour after last session, sends turnout/no-show/top-FAQ summary + offers to save recurring org defaults (*usual room, duration, check-in window, volunteer pool, standard questionnaire*) into a **transparent, editable Org Playbook** so *"Same workshop next Friday 3pm"* works in 1 turn.
4. **Real Notification Delivery:** Wire `AILeaderNotification` and high-priority readiness/approval alerts to Webpushr + Android push / in-app notification center (replacing mock-only `listLeaderNotifications()` in `cams-h5`).

### Track 4 — Multimodal & Rich Card UX (`cams-h5`, Zero Messaging v6 Changes)
1. **Poster / Flyer / WeChat Text → Instant Activity Proposal:** Upload poster image (to Core storage, referenced in bounded Messaging metadata) or paste raw announcement text → Vision/LLM extracts title, sessions, venue, capacity, description → validated `create_activity_bundle` card in 10 seconds instead of the 5-step wizard.
2. **Real Voice Input:** Complete/land real audio capture + ASR transcription (check existing `feat/messaging-voice-input` worktree vs. mock recorder in `composer.vue:52-57`).
3. **Paste / Photo of Name List → Bulk Volunteers or Special Checks:** Paste messy WeChat/Excel student lists or snap a sign-in sheet photo → resolve students, flag ambiguities, single batch proposal.
4. **Richer Proposal & Report Cards:** Inline quick-tweak buttons on `<PersonalProposalCard>` (*"Change time"*, *"Change capacity"*, *"Add volunteer"*), persistent context-aware action bar above the composer, preview-before-send option on chips, and expandable drill-downs on `<PersonalReportCard>`.

---

## 4. Deferred for Later Scale (Heavy Robustness — Track 1 Full Backlog)

Preserved here for when Campusly grows to many concurrent organizations and active groups:
- **Concurrent Worker Pool & Multi-Worker Queue Safety:** Decouple F8 intake loop from an `asyncio` bounded run pool (`worker.py:165-182`), refresh `now` per run instead of once per tick, and enforce single active run per group/DM via PostgreSQL partial unique indexes (`WHERE status = 'running'`) to eliminate the multi-worker `claim_next` race (`queue.py:451-485`).
- **HTTP Retry/Backoff + LLM Provider Fallback + Cost/Token Caps:** Retry idempotent Core/Messaging calls so transient 502s don't discard entire LLM runs; configure fallback LLM on 429/5xx; enforce `UsageLimits(total_tokens_limit=...)` and per-org daily token/request budgets; catch-all exception taxonomy in `_execute_one` with polite retryable failure replies.
- **Unified Observability & Metrics:** Fix API vs. worker split-brain in-memory `METRICS` (`metrics.py:8-46`) via Postgres gauges or dedicated worker metrics exporter + latency histograms + cross-service trace IDs (`Core ↔ AI ↔ Messaging`).
- **Durable Escalation Notification Outbox:** Fix partial-failure notification loss in V1 `question_run.py:317-336` and `leader_run.py:327-337` (persist `notified_at` rather than gating on `created=True`).
- **Personal DM Principal Scaling:** Migrate from one Messaging `agent:pa-<user_id>` principal per user to a single shared `agent:campusly-personal-assistant` principal (still distinct private 1:1 DM rooms per user!) or F8b app-scoped intake (`scope_kind='app'`) before scaling to hundreds/thousands of organizers.
- **Distributed Draft-Reply Rate Limiter & Hot Key Rotation:** Move in-memory draft-reply rate limits to Redis; support Core JWT key hot-reload without restart.
- **Golden Eval Harness:** Automated 40-scenario evaluation corpus (multi-turn create/clone/tweak, CJK time, ambiguous volunteer, stale conflict, prompt injection, chatter suppression) gated before prompt/model changes.
- **Core Post-Commit Outbox & H5/V2 Guardrail Alignment:** Reconcile orphan `executing` receipts, make post-commit side effects (group creation, cache warm) retryable, add `expected_version` checks on attendance/volunteer actions, extend `Cache-Control: no-store` to V1 Leader Panel proxies, and align H5 `update_session` / `extend_window` guardrails with V2.
