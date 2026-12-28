# Frontend Implementation Guide: V3 Composable Scheduled Actions (`cams-h5`, Slice 1)

**Target repository:** `cams-h5` (branch from `development` after PR #93 `528bd21`)
**Parallel development:** Built in parallel with backend **V3-S1a** (`campusly-ai-engine`) and **V3-S1b** (`CAMS`) using `cams-h5`'s existing mock seam (`src/modules/chat/data/chat.repository.ts`), then flipped to live API for 4-repo E2E. *(Note: Slice 2 AI Routines is deferred to a future milestone; `scheduled.vue` is structured cleanly so a future tab can be added later without rework.)*
**Rollout safety:** Backend feature flags (`AI_SCHEDULER_SLICE1_ENABLED` / `CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED`) remain **OFF** until `cams-h5` (H5 + Android APK) ships, ensuring older APKs never fall back to a generic `"Approve"` label on `schedule_action` cards (`personal-proposal-card.vue:1560-1578`).
**Frozen contracts:**
- [V3 Composable Scheduler Design (Slice 1)](../specs/2026-12-27-v3-scheduler-design.md)
- [Core Composable Scheduled Actions Contract (`V3-S1`)](../contracts/core-scheduler-v3.md)
- [AI Engine HTTP API & Messaging Metadata Contract §5.9](../contracts/engine-api.md)

---

## 1. Scope & Cross-Platform Guardrails (`V3-S1-UI`)

1. **`<PersonalProposalCard>` Schedule Previews (`src/modules/chat/components/personal-assistant/personal-proposal-card.vue`):**
   - Render `schedule_action` proposals (single or multi-step chained bundles `1..10`) by wrapping the **existing inner `V2Action` preview** inside a crisp **Schedule Header** showing the trigger badge (`Mon 28 Dec, 10:00`, `24h before Code Sprint · Sun 27 Dec, 14:00`, or `After Step 1: Publish Python Workshop`) and any `include_parent_created_group` pill (`+ New activity group`).
   - Render management actions: `reschedule_scheduled_action` (old time → new time diff), `cancel_scheduled_action` (noting that waiting chained steps cancel too), `resume_scheduled_action` (refreshed activity version / updated notice text), and the 5th `submit_president_request` inner variant (`Request scheduled publish/notice`).
   - Primary approve label: **`Schedule Action`** / **`Schedule {{ n }} Actions`** (wire `decision: 'approve', variant: 'execute'`).
   - Executed state shows **`View Scheduled`** deep-link button navigating to `modules/chat/pages/scheduled`.
   - Extend `PersonalAssistantMessage` (`kind: 'reply'` in `src/modules/chat/models/chat.types.ts:183-190`), `OrgNoticeMeta`, and `parsePersonalAssistantMetadata` / `parseOrgNoticeMetadata` (`src/modules/chat/data/api/chat.repository.api.ts:572-706`) to parse optional `scheduledActionId?: string` so DM pause/failure alerts (and scheduled notices) deep-link cleanly into `scheduled.vue?highlight=<id>`.
2. **New Scheduled Actions Page (`src/modules/chat/pages/scheduled.vue`):**
   - Register route `modules/chat/pages/scheduled` in `src/pages.json` (`"enablePullDownRefresh": true`).
   - Accessible from a compact **`Scheduled`** clock button in the Personal Assistant DM header (`room.vue` when `isPersonalAssistant === true`) and an optional subtle pill on the pinned Personal Assistant card in `inbox.vue`.
   - Displays **Upcoming / Paused** (top, amber highlight for `paused_stale` cards explaining why it paused!) and **History** (`succeeded`, `failed`, `cancelled`) filters + optional org filter chip.
   - Visually groups chained items (`after_schedule`) with a subtle connector badge (`Runs after: Publish Python Workshop`).
   - Direct 1-tap management actions (every mutation sends `expected_edit_rev: item.edit_rev`, and on `409 stale_scheduled_action` refreshes the list with a calm `"Updated elsewhere — refreshed"` toast!):
     - **`Run Now`** (visible ONLY on `pending` rows; confirmation modal; sends async `202` `POST .../run-now` with `{ expected_edit_rev }` and shows `"Queued to run now…"` toast + auto-refresh; on `paused_stale`, organizer must tap **`Resume`** first!).
     - **`Resume`** (visible ONLY on `paused_stale`; shows optional quick text/title editor for `post_group_notice` and **requires** a new date/time picker whenever `pause_reason` is `'trigger_time_passed'` or `'anchor_session_deleted'` OR `item.run_at` is `<= now + 60s`!).
     - **`Reschedule` / `Edit`** (on `pending` rows, opens campus-time date/time picker sheet using fixed UTC+8 math or Core's pre-formatted `run_at_local_label`; on `waiting_parent` rows, allows editing `delay_minutes` or notice text without detaching from the parent!).
     - **`Cancel`** (confirmation modal noting waiting chained steps will also cancel; sends `{ expected_edit_rev }`).
3. **Starter Chip Enhancement (`room.vue`):**
   - When an organizer holds `group_notice.send` or `activity.publish`, rotate a discoverable chip (e.g., `"Schedule a group notice"` / `"Show my scheduled actions"`), keeping the empty-room cap at 4 chips (`room.vue:188`).

### Mandatory Android `app-plus` & Cross-Platform Guardrails (`cams-h5/AGENTS.md`)
- **Zero browser-only globals** (`window.*`, `document.*`, `navigator.*`, `new URL`, `TextEncoder`, `TextDecoder`, `atob`, `btoa`, `localStorage`, `sessionStorage`, `.replaceAll`) outside `src/app/core/` and `src/uni_modules/` (enforced by `src/app/resources/cross-platform-guardrails.test.mjs`).
- **Campus timezone formatting:** Prefer Core's pre-formatted `run_at_local_label` (`Asia/Shanghai`), and use fixed UTC+8 math for local picker helpers (avoiding `Intl.DateTimeFormat` timezone tables that vary across Android V8 builds).
- **Safe-area insets:** Top header uses `var(--app-safe-top, env(safe-area-inset-top, 0px))` (checked by `android-compat.test.mjs:45-64`); fixed bottom bars/sheets use `var(--app-safe-bottom, env(safe-area-inset-bottom, 0px))` (checked by `cross-platform-guardrails.test.mjs:113-129`).
- **Pull-to-refresh parity:** Declare `"enablePullDownRefresh": true` for `modules/chat/pages/scheduled` in `src/pages.json` (checked by `android-compat.test.mjs:31-43`).
- **Verification before PR:** `npm run type-check && npm test && npm run test:push && npm run build:android` (mandatory whenever `src/pages.json` changes!). Attach compressed before/after headless Chrome screenshots (`430×932` & `360×800`, zero overflow) to the PR (never commit screenshots to git).

---

## 2. Exact API Endpoints & TypeScript DTOs

### 2.1 `src/app/core/constants/api.constants.ts`

Add under `MESSAGING_ENDPOINTS` (`api.constants.ts:77-118`, consistent with `/messaging/assistant/personal-dm` and `/messaging/assistant/proposals/*`):
```ts
// Slice 1 — Core Scheduled Actions (`GET`/`PATCH` share SCHEDULED_ACTION_DETAIL)
SCHEDULED_ACTIONS: '/messaging/assistant/scheduled-actions',
SCHEDULED_ACTION_DETAIL: (id: string) => `/messaging/assistant/scheduled-actions/${id}`,
SCHEDULED_ACTION_RESUME: (id: string) => `/messaging/assistant/scheduled-actions/${id}/resume`,
SCHEDULED_ACTION_CANCEL: (id: string) => `/messaging/assistant/scheduled-actions/${id}/cancel`,
SCHEDULED_ACTION_RUN_NOW: (id: string) => `/messaging/assistant/scheduled-actions/${id}/run-now`,
```
*(All mutation requests — `PATCH`, `resume`, `cancel`, `run-now` — MUST use `timeoutMs: 20_000` and `retryOnNetworkError: false`, matching `decideProposal` in `src/modules/chat/api/chat.api.ts:477-495`!)*

### 2.2 Wire & Domain Models (`src/modules/chat/models/chat.models.ts` & `chat.types.ts`)

```ts
export type ScheduledActionStatus =
  | 'waiting_parent'
  | 'pending'
  | 'running'
  | 'paused_stale'
  | 'succeeded'
  | 'failed'
  | 'cancelled';

export type ScheduleTriggerWire =
  | { type: 'at_time'; run_at: string }
  | {
      type: 'relative_to_event';
      activity_id: number;
      session_id?: number | null;
      anchor:
        | 'activity_start'
        | 'activity_end'
        | 'session_start'
        | 'session_end'
        | 'registration_open'
        | 'registration_close';
      offset_minutes: number;
      expected_resolved_run_at: string;
    }
  | {
      type: 'after_schedule';
      depends_on_ref: string;
      delay_minutes?: number;
    };

export interface HydratedScheduledActionResponse {
  id: string;
  title: string;
  edit_rev: number;
  action_type: string;
  status: ScheduledActionStatus;
  trigger_type: 'at_time' | 'relative_to_event' | 'after_schedule';
  run_at: string | null;
  run_at_local_label: string | null;
  linked_activity_id?: number | null;
  pause_reason?: string | null;
}

export interface ScheduledActionEventResponse {
  id: string;
  event_type:
    | 'created'
    | 'rescheduled'
    | 'edited'
    | 'paused_stale'
    | 'resumed'
    | 'attempted'
    | 'succeeded'
    | 'failed'
    | 'cancelled';
  edit_rev: number;
  from_status?: ScheduledActionStatus | null;
  to_status: ScheduledActionStatus;
  detail: Record<string, unknown>;
  created_at: string;
}

export interface ScheduledActionResponse {
  id: string;
  org_id: number;
  org_name: string;
  title: string;
  edit_rev: number;
  action_type: string;
  action_payload: Record<string, unknown>;
  trigger_type: 'at_time' | 'relative_to_event' | 'after_schedule';
  run_at: string | null;
  run_at_local_label: string | null;
  display_timezone: string;
  linked_activity_id?: number | null;
  linked_activity_title?: string | null;
  linked_session_id?: number | null;
  relative_anchor?: string | null;
  offset_minutes?: number | null;
  depends_on_schedule_id?: string | null;
  depends_on_title?: string | null;
  delay_minutes: number;
  stale_policy: 'pause_on_change' | 'auto_shift_only';
  status: ScheduledActionStatus;
  pause_reason?: string | null;
  attempts: number;
  max_attempts: number;
  execution_result?: ProposalExecutionResultResponse | null;
  error_code?: string | null;
  error_message?: string | null;
  executed_at?: string | null;
  cancelled_at?: string | null;
  created_at: string;
  events?: ScheduledActionEventResponse[];
}

export interface ScheduledActionsListResponse {
  items: ScheduledActionResponse[];
  total: number;
}

export interface PatchScheduledActionRequest {
  expected_edit_rev: number;
  trigger?: Extract<ScheduleTriggerWire, { type: 'at_time' | 'relative_to_event' }>;
  delay_minutes?: number;
  updated_notice_title?: string | null;
  updated_notice_text?: string;
}

export interface ResumeScheduledActionRequest {
  expected_edit_rev: number;
  trigger?: Extract<ScheduleTriggerWire, { type: 'at_time' | 'relative_to_event' }>;
  updated_notice_title?: string | null;
  updated_notice_text?: string;
}

export interface ScheduledActionEditRevRequest {
  expected_edit_rev: number;
}
```

Additive updates on existing Proposal, Notice & Reply DTOs (`chat.models.ts`, `chat.types.ts`, `chat.repository.api.ts:572-706`):
- `ProposalHydratedEntitiesResponse`: optional `scheduled_actions?: HydratedScheduledActionResponse[]`.
- `ProposalExecutionResultResponse`: optional `scheduled_action_ids?: string[]`, `cancelled_scheduled_action_ids?: string[]`, `resumed_scheduled_action_ids?: string[]`.
- `PersonalAssistantMessage` (`kind: 'reply'`): optional `scheduledActionId?: string` parsed from `metadata.scheduledActionId`.
- `OrgNoticeMeta`: optional `scheduledActionId?: string` parsed from `metadata.scheduledActionId` (preserving required `orgId` and `orgName` check!).

---

## 3. `<PersonalProposalCard>` & `scheduled.vue` UX Rules

Inside `personal-proposal-card.vue`, do **not** duplicate all 14 action layouts for `schedule_action`:
- Render a compact **Schedule Banner** above the reused inner action preview:
  - `at_time`: `Scheduled · Mon 28 Dec, 10:00`
  - `relative_to_event`: `24h before Code Sprint starts · Sun 27 Dec, 14:00` (shows BOTH the rule and the C7-bound resolved local clock time!)
  - `after_schedule`: `Runs right after Step 1 (Publish Python Workshop)` (or `+5 min after ...`)
- If inner action is `post_group_notice` with `include_parent_created_group: true`, render a clear target chip **`+ New activity group (created on publish)`** alongside any explicit group chips.
- Status pills on `scheduled.vue`:
  - `pending` → calm blue **`Scheduled`**
  - `waiting_parent` → muted slate **`Waiting for previous step`**
  - `running` → animated teal **`Running…`**
  - `paused_stale` → amber **`Paused · Review needed`** with human-readable `pause_reason` copy:
    - `activity_changed` → *"Activity draft was edited after scheduling."*
    - `activity_facts_changed` → *"Activity venue or schedule changed — review notice text before sending."*
    - `anchor_session_deleted` → *"The linked session was deleted — pick a new time."*
    - `trigger_time_passed` → *"The event moved and this reminder's time has already passed."*
  - `succeeded` → green **`Completed`** (shows `delivered_groups` / `failed_groups` summary if notice, or subtle warning note if `error_code === 'group_create_failed'`)
  - `failed` → red **`Failed`** (with `error_message`)
  - `cancelled` → neutral **`Cancelled`**

---

## 4. Mock Mode Scenarios (`src/modules/chat/data/mock/`)

Add deterministic mock fixtures so `V3-S1-UI` is fully verifiable in headless Chrome before live merge:
1. **Chained Launch Proposal:** 3-step `schedule_action` card — Step 1 `publish_activity(create_group=true)` at `Mon 28 Dec, 10:00` → Step 2 `post_group_notice` (`after_schedule`, `depends_on_ref`, `include_parent_created_group=true` + `CESS Members`) → Step 3 `relative_to_event` reminder `24h before session start` (`Sun 27 Dec, 14:00`).
2. **Scheduled Actions Management Page (`scheduled.vue`):** Populated with: (a) a `pending` timed publish + chained `waiting_parent` notice, (b) a `paused_stale` reminder (`activity_facts_changed` with 1-tap `Resume` / `Edit & Resume` / `Cancel`, NO direct `Run Now` while paused!), (c) a `succeeded` partial-delivery notice (`2/3 delivered · 1 failed`), (d) a `failed` (`permission_denied`) history item, and (e) a DM alert message with `scheduledActionId` deep-link chip + `org_notice` with `scheduledActionId`.

---

## 5. Verification Checklist (`cams-h5`)

- `npm run type-check`
- `npm test` (unit tests for `scheduled.vue` states/filters/actions/`expected_edit_rev` conflict refresh, `<PersonalProposalCard>` `schedule_action` / management / 5th member-request renderers, `parsePersonalAssistantMetadata` & `parseOrgNoticeMetadata` for `scheduledActionId`, `cross-platform-guardrails.test.mjs` including fixed-bottom safe-area check, and `android-compat.test.mjs` verifying `enablePullDownRefresh` & top safe-area vars)
- `npm run test:push`
- `npm run build:android` (mandatory whenever `src/pages.json` is edited!)
- Headless Chrome captures at `430×932` and `360×800` (zero horizontal overflow, before/after screenshots attached to the PR, never committed to git).
