# Composable Organizer Scheduler (Slice 1): Core Scheduled Actions — Design (AI Engine v3)

**Date:** 27 December 2026
**Status:** Frozen for **V3-S-M0** contract baseline (extends [V3-M2 Command Center Design](2026-12-26-v3-m2-command-center-design.md), [V3 Phase 1 Org Members & Dynamic Powers Design](2026-12-25-v3-org-members-and-powers-design.md), and [V2 Personal Assistant Design](2026-12-23-personal-assistant-v2-design.md))
**Base branch:** `development` (`campusly-ai-engine` @ `8606c88` after `v3-m2-verified` at `89d45f5`; `CAMS` @ `a8c94c3e` Alembic head `a9d4e7c2f510`; `cams-h5` @ `528bd21`; `campusly-messaging` @ `c84d7e9` frozen Schema v6, tagged `f8-verified` at `f8afdf5`)
**Companion contracts & guides:**
- [Core Composable Scheduled Actions Contract (`V3-S1`)](../contracts/core-scheduler-v3.md)
- [AI Engine HTTP API & Metadata Contract §5.9](../contracts/engine-api.md)
- [V3 Scheduler Architectural Decisions (ADR)](../decisions/v3-scheduler.md)
- [Parallel Frontend Implementation Guide (`cams-h5`)](../guides/frontend-v3-scheduler-guide.md)

---

## 1. Intent and Product Thesis

**V3-M2** (`v3-m2-verified`) turned the Personal Assistant DM into an immediate single-tap command center for activities, sessions, attendance windows, volunteers, multi-group notices, group knowledge, and org delegation. Every operation runs as a small, typed, validated `V2Action` building block gated by `PermissionService` (C6) and human approval receipts (C7/C10).

In day-to-day campus club operations, organizers frequently draft an action now and want it executed later — *"publish this workshop draft Monday at 10:00, and once published announce it in CESS Members and the new activity group"*, *"send a reminder 24 hours before Code Sprint starts"*, *"open a 15-minute live QR check-in window 10 minutes after Session 1 starts"*, or *"publish the room passcode to group assistant knowledge 30 minutes before start and remove it 2 hours after end."*

**V3-S1 (Slice 1 — Deterministic Scheduled Actions, owned by Core `CAMS`)** adds scheduling as a **single composable wrapper block (`schedule_action`)** around an explicit **14-action operational allowlist**, reusing the existing `V2Action` schemas, Core validator/executor (`personal_assistant_executor.py`), and H5 `<PersonalProposalCard>` UI:

- **Natural-language & dynamic triggers:** Organizers never have to supply exact timestamps. Natural phrases (*"tomorrow morning"*, *"10 minutes after start"*, *"right after publishing"*) resolve cleanly into 3 trigger types (`at_time`, `relative_to_event`, `after_schedule`), and the Proposal Card always displays the exact resolved local campus time (`Asia/Shanghai`) bound into the C7 hash before approval.
- **One-level intra-bundle chaining (`after_schedule`):** Supports *"publish Monday 10:00 → send official notice immediately after (including the newly created activity group)"* in a single atomic approval, with unconditional cascade-cancel if the parent fails or is cancelled.
- **Noise-free stale protection:** Uses `act-<16hex>` for versioned activity/session mutations and a new shared `facts-<16hex>` hash (`compute_activity_facts_version`, works on `DRAFT` and ignores student signups/status) for activity-linked notices — so venue/time edits pause and alert the organizer instead of broadcasting outdated room numbers, while student registrations and `DRAFT -> PUBLISHED` transitions never trigger false alarms.

### Why Core (`CAMS`) Owns Slice 1 (and Why NOT `campusly-messaging` or `campusly-ai-engine`)

> **Rule of thumb:** Put a scheduler next to the preconditions that must still be true when the timer fires — not next to the delivery pipe.

| Service | Role in V3-S1 | Why |
| --- | --- | --- |
| **`CAMS` (Core)** | **Owns Slice 1** (`scheduled_actions` + `scheduled_action_events` + durable `FOR UPDATE SKIP LOCKED` sweep + H5 REST management + read-only `/ai-tools/v2/*`) | Owns org powers (`PermissionService`), user active status, and `activities`/`activity_sessions` (enabling atomic `relative_to_event` auto-shift, cancellation, and stale-fact detection in the same DB TX). Executes due human-approved writes even if AI Engine is offline. Keeps `AI -> Core` 100% read-only / dry-run validate (V2 Decision #2). |
| **`campusly-ai-engine`** | Drafts & explains `schedule_action` proposals via read-only Core tools, and delivers Core-pushed DM alerts (`Core -> AI` `POST /v1/personal-dms/{user_id}/notifications`, migration `0006`) | Owns Personal DM conversational turns, NLP time parsing (`Asia/Shanghai`), and DM message rendering. Holds **zero Core write scopes**. |
| **`campusly-messaging`** | **Untouched** (frozen Schema v6, `f8-verified`) | Generic transport and canonical history reusable by any application; knows nothing about Campusly orgs, powers, or activities. Receives normal `send_message_as_human` / agent messages at fire time. |

### Future Direction (Explicitly Deferred Out of This Milestone)

**Slice 2 — Agentic Scheduled Routines (`scheduled_routines` in `campusly-ai-engine`)** — e.g., *"Every evening at 21:00, look across all my org groups and DM me a summary or prepare a Proposal Card"* — is **explicitly deferred to a future milestone (`V3-S2`)** after `V3-S1` is implemented, verified, and tagged (`v3-s1-verified`). No Slice 2 database tables, migrations (`0007`), routes, DTOs, worker changes, or H5 tabs are frozen in `V3-S-M0`.

---

## 2. Scope, Allowlist, Non-Goals, and Anti-Goals

### 2.1 In Scope — V3-S1 (Core Composable Scheduled Actions)

1. **Append-only Core migration** off `a9d4e7c2f510`: adds `scheduled_actions` (with `edit_rev`, immutable `action_payload` outside audited `PATCH`/`reschedule`/`resume`, canonical `payload_sha256`, separate `next_attempt_at` backoff/`run-now` timestamp, `delivery_progress` JSONB, `approval_receipt_id` FK, and plain indexed `linked_activity_id`/`linked_session_id` mirroring target IDs across all trigger types) plus append-only `scheduled_action_events` (audit log + uncollapsed DM notification outbox with per-event backoff/poison isolation).
2. **Composable `schedule_action` wrapper & 3 trigger types:**
   - `at_time`: exact UTC timestamp (`>= now + 60s`, `<= now + 365 days`, enforced at both dry-run and approval).
   - `relative_to_event`: `activity_id` (+ `session_id` for session anchors) + `anchor` (`activity_start`, `activity_end`, `session_start`, `session_end`, `registration_open`, `registration_close`) + `offset_minutes` (`-43200..+43200`) + `expected_resolved_run_at` (bound into C7 hash!). Core resolves `run_at` live and atomically shifts/pauses/cancels when the activity or session changes.
   - `after_schedule` *(intra-bundle, depth 1)*: `depends_on_ref` referencing an earlier root (`chain_depth = 0`) step in the same proposal bundle + `delay_minutes` (`0..10080`, max `5` children per parent). Parent and children are inserted atomically in one TX; children start in `'waiting_parent'`, arm when parent finishes `'succeeded'`, and unconditionally cascade-cancel if parent fails or cancels. *(Cross-proposal `depends_on_schedule_id` attachment and detaching chained rows are intentionally deferred out of Slice 1 to keep chaining race-free.)*
   - **Chained `publish_activity(create_group=True)` → `post_group_notice`:** Supports opt-in `include_parent_created_group: bool = False` (when `True`, permits `0..9` extra `conversation_ids` so a post-publish notice can target existing org groups AND/OR the brand-new activity group created by Step 1).
3. **Explicit 14-action `SchedulableAction` allowlist** (§2.2 below), plus **4 Slice 1 `V2Action`s** (`schedule_action` requiring inner action authority; plus owner-only `reschedule_scheduled_action`, `cancel_scheduled_action`, `resume_scheduled_action` carrying optimistic-concurrency `expected_edit_rev`) and **1 additive `MemberRequestInnerAction` variant** (`schedule_action` restricted to `publish_activity` or `post_group_notice`).
4. **Shared `compute_activity_facts_version` (`facts-<16hex>`) & Read/Hydration Exposure:**
   - Hashes stable organizer-facing public content & schedule facts (`title`, `description`, `dates`, `sessions` time/venue/status) on BOTH `DRAFT` and live activities while excluding volatile fields (`status`, `updated_at`, `published_at`, `remaining_spots`, `waitlist_length`, `reviewer_emails`).
   - Exposed on `OrganizerActivityDetailOut.facts_version`, `HydratedActivityOut.facts_version`, and `ValidateProposalOut.expected_facts_versions` (`ValidateProposalResult` in AI Engine) so AI Engine always reads Core's authoritative hash directly.
   - Because `DRAFT -> PUBLISHED` does not alter `facts-<16hex>`, a `publish_activity -> post_group_notice` chain works with **zero silent payload mutation / re-baselining**!
   - Versioned mutations (`act-<16hex>`) and activity-linked notices (`facts-<16hex>`) strictly enforce `stale_policy = "pause_on_change"` (`auto_shift_only` rejected with `422`).
5. **Atomic Core activity/session reconciliation & strict global lock order:**
   - Every multi-table Core TX obeys **`activities (id ASC)` → `scheduled_actions (chain_depth ASC, id ASC)`** (parents `chain_depth=0` always lock before children `chain_depth=1`).
   - Every Core activity/session mutation route and executor path acquires `Activity FOR UPDATE` and calls `reconcile_scheduled_actions_for_activity_tx` pre-commit inside the same TX (`delete_session` calls it **after** `session.delete` + `flush` + `_sync_activity_dates` so both `anchor_session_deleted` and post-delete `facts-*` changes are caught accurately in one pass).
6. **Durable execution + `Core -> AI` DM notifications:**
   - Core sweep claims 1 row per iteration via separate partial-index queries (`FOR UPDATE SKIP LOCKED`, `90s` lease).
   - Non-`publish_activity` Core-DB actions commit mutation + `succeeded` + child arming + event row **atomically in TX 2**, then run best-effort `live_updated` post-commit effects (cache warm, V1 recheck, priority reschedule).
   - `publish_activity(create_group=True)` commits DB publish (`db_committed=True`) in TX 2 → runs idempotent `ensure_activity_group_created` (`client_key=pa-act-{activity_id}`) → finalizes TX 3 (`succeeded`, arm children, write event) → runs `run_publish_non_group_effects` **once** after TX 3 commits (so `create_group` retries never double-push!).
   - External actions (`post_group_notice`, `*_group_knowledge`) re-verify live `PermissionService` + live Messaging `manager`/member status outside DB TX, reuse `_build_org_notice_metadata` (+ `scheduledActionId`) so `cams-h5` keeps the `✦ Official Notice · <Org>` badge, use `edit_rev`-scoped Schema-v6-safe `client_key`s (`sched-{id}-v{edit_rev}-{cid}`), and track `delivery_progress` JSONB for idempotent partial-group retries.
   - Append-only AI Engine migration `0006_v3_scheduler_notifications` adds resync-exempt run kind `'personal_dm_notification'` and `POST /v1/personal-dms/{user_id}/notifications` (`Core -> AI`, scope `personal_dms:notify`, body field `scheduled_action_id`, reply metadata `scheduledActionId`, structured `{label, message}` suggestions). Core's `sweep_unsynced_scheduled_action_notifications` drains `scheduled_action_events` with per-event backoff, poison-row isolation, and `force_resync=True` 404 recovery.
7. **Unified management (DM + H5) & Flag-Gated Rollout:** Read-only `/ai-tools/v2/orgs/{org_id}/scheduled-actions*` for Personal DM + H5 REST `/api/messaging/assistant/scheduled-actions*` (`GET`, `PATCH`, `POST .../cancel`, `POST .../resume`, async `202` `POST .../run-now`, all enforcing `expected_edit_rev`) + new H5 **`Scheduled`** screen (`modules/chat/pages/scheduled.vue`) and `<PersonalProposalCard>` schedule header/preview. Feature-flagged off (`AI_SCHEDULER_SLICE1_ENABLED` / `CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED`) until `cams-h5` / Android APK ships so older builds never show generic `"Approve"` for time-shifted schedules.

### 2.2 Complete 27-Action `SchedulableAction` Classification

| Decision | Count | Actions | Rationale |
| --- | --- | --- | --- |
| **ALLOWED in `SchedulableAction`** | **14** | `post_group_notice`, `publish_activity`, `update_activity`, `add_session`, `update_session`, `create_attendance_window` *(fixed `is_live=False` disallowed under `relative_to_event`)*, `extend_attendance_window`, `activate_attendance_window`, `deactivate_attendance_window`, `assign_session_volunteers`, `remove_session_volunteer`, `add_group_knowledge`, `update_group_knowledge`, `remove_group_knowledge` | Operational organizer actions with checkable fire-time preconditions (`act-*`, `facts-*`, live `PermissionService`, live Messaging role). Covers timed notices, launches, delayed live QR windows (`is_live=True` at `session_start + 10m`), volunteer shifts, and timed FAQ release/expiry. |
| **EXCLUDED (Denylist)** | **13** | `create_activity_bundle` *(draft now + schedule `publish_activity`)*; `delete_session` *(destructive/irreversible)*; `answer_group_escalation`, `resolve_group_conflict`, `dismiss_group_escalation` *(live Q&A triage goes stale)*; `add_org_member`, `update_org_member_powers`, `update_org_member_title`, `remove_org_member`, `assign_acting_president`, `revoke_acting_president`, `add_org_group_leader` *(high-risk org governance; grants already have `expires_at`)*; `submit_president_request` *(wraps the opposite direction)* | Prevents destructive surprises, stale Q&A replies, and unattended governance/privilege mutations. |

### 2.3 Explicit Non-Goals & Anti-Goals

- **Non-Goals:** Slice 2 AI Engine `scheduled_routines` / recurring multi-group scans (deferred to future `V3-S2`); cross-proposal `depends_on_schedule_id` or multi-depth (`>1`) DAGs; generic student-to-student scheduled DMs; normal group-chat composer scheduling; TEAM-mode scheduled actions (deferred until V3-M4); autonomous LLM writes; cron expressions; changes to frozen `campusly-messaging` Schema v6.
- **Anti-Goals:** Any write scope on `/ai-tools/v2/*` (`AI -> Core`); mutating an approved `action_payload` without audited `PATCH`/`reschedule`/`resume` + `edit_rev` bump + event row; broadcasting stale venue/time text or announcing a failed publish; holding PostgreSQL transactions open across HTTP; violating lock order `activities (id ASC) -> scheduled_actions (chain_depth ASC, id ASC)`.

---

## 3. Architecture & Lifecycle Diagrams

### 3.1 System Boundary (`V3-S1`)

```mermaid
flowchart LR
  subgraph H5["cams-h5 (H5 + Android)"]
    DM["Personal Assistant DM\n(Proposal Cards + Alert Chips)"]
    SCH["Scheduled Page\n(Upcoming / Paused / History)"]
  end

  subgraph CORE["CAMS (Core — Slice 1 Owner)"]
    API["REST /assistant/scheduled-actions*\n+ read-only /ai-tools/v2/*"]
    DB1[("PostgreSQL\nactivities, ai_approval_receipts,\nscheduled_actions, scheduled_action_events")]
    SWEEP["Durable Sweeps\n(1-row SKIP LOCKED + DM outbox)"]
    EXEC["Shared V2/V3 Executor\n(live C6 + Messaging checks)"]
  end

  subgraph AI["campusly-ai-engine (Drafting & Alerts)"]
    AIAPI["Core -> AI HTTP\n(POST /v1/personal-dms/{uid}/notifications)"]
    DB2[("PostgreSQL\nproposals, runs (0006)")]
    WKR["Worker Loop\n(DM turns + notification delivery)"]
  end

  MSG["campusly-messaging\n(Frozen Schema v6 — Untouched)"]

  DM -->|Approve / Cancel| API
  SCH -->|List / Reschedule / Resume / Cancel / Run Now| API
  API --> DB1
  SWEEP -->|TX1 Claim 1 row| DB1
  SWEEP --> EXEC
  EXEC -->|send_message_as_human / create_group| MSG
  SWEEP -->|Core -> AI outbox notify| AIAPI
  AIAPI --> DB2
  WKR --> DB2
  WKR -->|Read-only /ai-tools/v2/*| API
  WKR -->|DM turns & alert posts| MSG
```

### 3.2 Chained Publish + Post-Publish Notice Lifecycle

```mermaid
sequenceDiagram
  participant O as Organizer (cams-h5)
  participant C as Core (CAMS)
  participant AI as AI Engine
  participant MSG as Messaging v6

  O->>MSG: "Publish Workshop Mon 10:00, then announce in CESS Members + new group"
  MSG->>AI: F8 event (agent:pa-org)
  AI->>C: GET /ai-tools/v2/activities/42 -> version=act-*, facts_version=facts-*
  AI->>C: POST /ai-tools/v2/proposals/validate (step_1 publish + step_2 after_schedule(step_1), facts-*)
  AI->>MSG: Proposal Card showing Mon 10:00 publish -> chained notice
  O->>C: POST /proposals/{p1}/decisions (approve)
  C->>C: Single TX (advisory lock -> lock Activity#42): Receipt + Action#1 (pending) + Action#2 (waiting_parent -> #1)
  C->>AI: finalize-decision(p1) -> DM confirms "Scheduled 2 actions"

  Note over C: Monday 10:00 UTC arrives (works even if AI Engine is offline!)
  C->>C: TX1: Claim Action#1 (1-row FOR UPDATE SKIP LOCKED, lease 90s)
  C->>C: TX2: Lock Activity#42 -> C6 check -> act-* match -> status=PUBLISHED -> db_committed=true
  C->>MSG: ensure_activity_group_created(client_key=pa-act-42) -> conv_new
  C->>C: TX3: Mark Action#1 succeeded (group_conversation_id=conv_new), clear lease, arm Action#2 (pending, run_at=now)
  C->>C: Run publish non-group post-effects once (cache warm, reminders, push)
  C->>C: Claim Action#2 -> live C6 + live Messaging manager check on [CESS Members, conv_new] + facts-* match
  C->>MSG: send_message_as_human(client_key=sched-{id2}-v1-{cid}, _build_org_notice_metadata + scheduledActionId)
  C->>C: TX3: Mark Action#2 succeeded (delivered_groups=[2]) + insert scheduled_action_events outbox row
  C->>AI: POST /v1/personal-dms/{owner}/notifications (Core -> AI, swept with backoff if offline)
  AI->>MSG: DM summary: "Published Workshop & delivered notice to 2/2 groups"
```

### 3.3 Activity Edit & Stale-Fact Protection

```mermaid
sequenceDiagram
  participant O as Organizer
  participant C as Core (CAMS)
  participant AI as AI Engine

  O->>C: PATCH /api/activities/42 (change venue B201 -> C305, shift start Sat -> Sun)
  C->>C: Same TX: Lock Activity#42 -> update fields -> Lock dependent scheduled_actions (chain_depth ASC, id ASC)
  Note over C: Relative notice expected_facts_version != new facts-* hash!
  C->>C: Shift run_at to Sun-24h, next_attempt_at=NULL, status='paused_stale', pause_reason='activity_facts_changed', insert event row
  C-->>O: 200 OK (activity updated)
  C->>AI: POST /v1/personal-dms/{owner}/notifications ("Venue/time changed — paused reminder for review")
  AI-->>O: DM alert with {label, message} chips carrying scheduled_action_id + scheduledActionId metadata
```

---

## 4. Phased Delivery Milestones (Flag-Gated Lockstep)

| Milestone | Repo(s) | Scope | Dependency |
| --- | --- | --- | --- |
| **V3-S-M0** *(this blueprint)* | `campusly-ai-engine` (docs only) | Freeze Slice 1 Core Composable Scheduled Actions design spec, [core-scheduler-v3.md](../contracts/core-scheduler-v3.md), [engine-api.md §5.9](../contracts/engine-api.md), [V3 Scheduler ADR](../decisions/v3-scheduler.md), [V3 Scheduler H5 guide](../guides/frontend-v3-scheduler-guide.md), and roadmap | Depends on merged `v3-m2-verified` (`development`) |
| **V3-S1a** *(AI Engine Slice 1 — deploy first, flag off)* | `campusly-ai-engine` | Migration `0006_v3_scheduler_notifications` (`'personal_dm_notification'`), `POST /v1/personal-dms/{user_id}/notifications`, recursive `exclude_unset=True` in `serialize_v2_action`, widened `V2Action` / `OrganizerActivityDetail` (`facts_version`) / `HydratedEntities` / `ValidateProposalResult` / `ProposalExecutionResultOut` (`extra="forbid"`), `build_v2_reply_metadata` `scheduledActionId`, read-only `CoreClient` scheduled-actions methods, Personal DM scheduling tools/prompts/diff/chip intents, feature flag `CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED`, real-Postgres tests | Depends on **V3-S-M0** |
| **V3-S1b** *(Core Slice 1 — deploy second, flag off)* | `CAMS` | Append-only migration off `a9d4e7c2f510` (`scheduled_actions` + `scheduled_action_events`), `compute_activity_facts_version` (`facts-*`) + read/hydration exposure, flush-only executor refactor + parity tests, atomic TX2 finalize for non-publish actions + `live_updated` effects, publish `create_group` retry + post-TX3 non-group effects, 1-row `FOR UPDATE SKIP LOCKED` sweep + poison-safe DM outbox sweep (`force_resync=True`) + FK/outbox-safe retention sweep, atomic activity/session hooks (post-delete flush on `delete_session`, `FOR UPDATE` on `reviewers`), read-only `/ai-tools/v2/orgs/{org_id}/scheduled-actions*`, H5 REST `/api/messaging/assistant/scheduled-actions*` (`expected_edit_rev`), `AI_SCHEDULER_SLICE1_ENABLED`, real-Postgres & barrier deadlock tests | Depends on **V3-S-M0** (deploy after/with **V3-S1a**) |
| **V3-S1-UI** *(parallel — ship H5 + Android APK before enabling Slice 1 flags!)* | `cams-h5` | `<PersonalProposalCard>` schedule header/trigger/chain previews + 4 schedule-op renderers + 5th member-request renderer, new `modules/chat/pages/scheduled.vue` (Upcoming/Paused/History + Cancel / Reschedule / Resume / async Run Now sending `expected_edit_rev`), header entry from Personal DM room & inbox, `scheduledActionId` deep-link on reply alerts & `org_notice`, mock scenarios + Android/H5 checks + screenshots | Depends only on **V3-S-M0** |
| **V3-S1c** *(Slice 1 Live 4-Repo E2E)* | All 4 repos (Messaging untouched) | Enable Slice 1 flags on staging/local stack; run live 4-repo E2E + real LLM smoke + headless Chrome walkthrough covering fixed, relative-to-event, chained publish→notice (`include_parent_created_group`), venue-edit `paused_stale` → resume, session-delete `anchor_session_deleted` + notice pause, `expected_edit_rev` conflict, permission revocation fail-closed, and Core-fires-while-AI-offline recovery → tag **`v3-s1-verified`** | Depends on **V3-S1a + V3-S1b + V3-S1-UI** |
| **Deferred / Future: V3-S2** | `campusly-ai-engine` + `CAMS` + `cams-h5` | Agentic AI Scheduled Routines (`scheduled_routines`, multi-group bounded scan, quiet-skip, `origin='scheduled_task'` Proposal Cards, concurrent routine worker isolation) — separate M0 contract freeze after `v3-s1-verified` | Depends on **`v3-s1-verified`** + owner authorization |

---

## 5. Recorded Owner Decisions (27 December 2026)

1. **Focus solely on Slice 1 (`V3-S1`) and defer Slice 2:** Freeze and build deterministic Core `scheduled_actions` first (`v3-s1-verified`); totally defer agentic AI Engine `scheduled_routines` to a future milestone with its own M0 contract freeze. `campusly-messaging` stays frozen Schema v6 (`f8-verified`) with zero changes.
2. **Composable block-wise allowlist:** Core's generic `schedule_action` wrapper supports all **14 operational `V2Action` blocks** (notices, publish, activity/session updates, attendance windows including delayed live QR windows, volunteers, group knowledge) while excluding 13 destructive, live-triage, and org-governance mutations.
3. **Natural-language & dynamic triggers (race-free depth-1 chaining):** Supports `at_time`, `relative_to_event` (live-computed from Core's activity/session times and C7-bound via `expected_resolved_run_at`), and intra-bundle depth-1 `after_schedule` (`depends_on_ref`, including opt-in `include_parent_created_group` on `publish_activity(create_group=True) -> post_group_notice`). Cross-proposal attachment and detaching chained rows are deferred out of Slice 1.
4. **Noise-free stale protection without silent payload mutation:** Uses `act-<16hex>` for versioned Core mutations and new `facts-<16hex>` (`compute_activity_facts_version`, exposed via Core read/hydration DTOs, works on `DRAFT` and ignores student signups/`DRAFT->PUBLISHED`) for activity-linked notices; mandatory `pause_on_change` for both; `action_payload` is immutable outside audited `PATCH`/`reschedule`/`resume` (`edit_rev` + `expected_edit_rev`).
5. **Flag-gated rollout protecting older H5/Android APKs:** Deploy `V3-S1a` (`campusly-ai-engine`, flag off) → `V3-S1b` (`CAMS`, flag off) → ship `V3-S1-UI` (`cams-h5` H5 + Android APK) → enable Slice 1 feature flags.
