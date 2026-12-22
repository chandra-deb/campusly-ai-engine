# Frontend Implementation Guide: M3 Assistant Enablement, Linked Activities & Private Viewer Status Bar (`cams-h5`)

**Target repository:** `cams-h5` (branch from `grp-h5-assistant` after the M2 Leader Panel PR lands, or on a clean stacked task branch/worktree)
**Companion guide (implement first or in parallel):** [M2 Leader Panel & Inline `Remembered · Undo` Guide](frontend-leader-panel-guide.md) (covers the 9 `/messaging/groups/{cid}/assistant/{settings,knowledge,escalations,conflicts}` proxy routes).
**Backend implementation:** `Campusly-Core` branch `m3/core-ai-integration` (migration `d4f8a1c3e209`).

---

## 1. Scope & Non-Goals

### In scope (build on top of the M2 Leader Panel frontend wiring)
1. **Create Group with Linked Activities & Assistant (`create-group.vue`):**
   - Fetch eligible activities (`GET /api/messaging/assistant/eligible-activities`) in live mode.
   - Allow eligible organizers (org president or activity creator) to pick 1+ activities from the same organization and toggle **"Enable Group Assistant"** (`enable_assistant: true`, optional `assistant_mode`) when creating a group.
   - Regular students (`eligibleActivities.length === 0`) continue creating plain casual groups seamlessly with zero extra friction.
2. **Enable Assistant on an Existing Group (`group-info.vue`):**
   - For group leaders (`isLeader === true`) in a group where `assistantEnabled === false` and `linkableActivities.length > 0`, show a clean **"Enable Assistant"** card calling `POST /api/messaging/groups/{cid}/assistant/enable`.
3. **Linked Activities Management (`group-info.vue` + `linked-activities.vue`):**
   - Hydrate `coveredActivities` from `GET /api/messaging/groups/{cid}` (`linked_activities`, `org_id`, `org_name`, `assistant_enabled`) and `linkableActivities` from `GET /api/messaging/assistant/eligible-activities`.
   - Lift the `v-if="isMock"` gate on `<LinkedActivities />` and wire `linkActivity` (`POST .../activities`) and `unlinkActivity` (`DELETE .../activities/{aid}`).
4. **Private Viewer Top Activity Status Bar (`room.vue`):**
   - Hydrate `room.activities` (from group detail's `linked_activities`) and `room.viewerStatuses` (from `GET /api/messaging/groups/{cid}/viewer-statuses`) in `ApiChatRepository.getRoom()`.
   - Lift the `isMock` gate on `.activity-bar` in `room.vue` so every member sees **strictly their own** private status badge (`Checked in`, `Check-in open`, `Registered`, `Waitlist #N`, `Not registered`, or `Walk-in`).
5. **Activity Page → Group Chat Card (`activity-group-card.vue`):**
   - Wire `getActivityGroupPreview(activityId)` and `openActivityGroup(activityId)` in `ApiChatRepository` via `GET /api/messaging/activities/{activity_id}/groups`.

### Explicitly out of scope (deferred)
- **Push notifications & inbox escalation alert banners (`leader-alert`):** Push provider is intentionally deferred; keep `listLeaderNotifications()` returning `[]`.
- **DM `Draft reply` & post-send save prompt:** M4.
- **9 Leader Panel proxy routes & inline `Remembered · Undo`:** Already covered verbatim in [frontend-leader-panel-guide.md](frontend-leader-panel-guide.md).

---

## 2. Authorization & Privacy Rules

- **Who can enable the assistant or link/unlink activities:**
  - Active **organization president** (real or acting) of the activity's organization, **OR** the **creator of that activity** (`activity.created_by == current_user.id`).
  - Non-president activity creators may enable the assistant only for groups that link at least one activity they created; org-wide assistant enablement without linked activities (`activity_ids: []`) requires an active organization president.
  - Mutating an existing group (`enable`, `link`, `unlink`) ALSO requires the caller to be a Messaging group **`manager`** (`isLeader === true`).
- **Same-organization isolation:**
  - All linked activities in a group must belong to the **same `org_id`**. In the UI, once the user selects one activity in `create-group.vue` (or once `group.orgId` is set in `group-info.vue`), filter or disable activities from other organizations so users never hit `409`.
- **Draft activity visibility:**
  - Managers see linked `DRAFT` activities in `GET /api/messaging/groups/{cid}`; regular members only receive publicly visible activities (`PUBLISHED`, `ACTIVE`, `COMPLETED`) from Core automatically.
- **Private viewer status isolation:**
  - `GET /api/messaging/groups/{cid}/viewer-statuses` returns `Cache-Control: no-store` and contains ONLY the logged-in user's own registration/waitlist/check-in status. Never cache it across account switches (`resetSession` must clear it), and never include it in sent messages.
- **AI Engine outage resilience:**
  - Creating or enabling an assistant group returns `assistant_synced: false` if AI Engine is temporarily offline — the group chat and Messaging agent membership still succeed immediately, and the first `/assistant/*` call lazily completes registration once AI Engine recovers.
  - If `viewer-statuses` or `eligible-activities` returns `404`/`503`, degrade gracefully (empty list) without breaking chat rooms or group info.

---

## 3. Frozen `H5 → Core (CAMS)` Wire Contract (M3 Additions)

All paths are relative to `API_CONFIG.BASE_URL` (e.g. `/api`), authenticated with the standard Campusly user session Bearer JWT.

### Endpoint Summary

| Endpoint (under `API_CONFIG.BASE_URL`) | Method | Who | Purpose |
| --- | --- | --- | --- |
| `/messaging/assistant/eligible-activities` | `GET` | Authenticated user | Activities caller can link / enable assistant for |
| `/messaging/groups` | `POST` | Authenticated user (org/assistant requires president or activity creator) | Create casual or assistant-enabled org/activity group |
| `/messaging/groups/{cid}` | `GET` | Group member | Enriched with `org_id`, `org_name`, `assistant_enabled`, `agent_sub`, `linked_activities` |
| `/messaging/groups/{cid}/assistant/enable` | `POST` | Group manager + president/creator | Enable org AI assistant on an existing group |
| `/messaging/groups/{cid}/activities` | `POST` | Group manager + president/creator | Link a same-org activity to a group |
| `/messaging/groups/{cid}/activities/{activity_id}` | `DELETE` | Group manager + president/creator | Idempotently unlink an activity (`204`) |
| `/messaging/groups/{cid}/viewer-statuses` | `GET` | Group member | Caller's own private status per linked visible activity |
| `/messaging/activities/{activity_id}/groups` | `GET` | Authenticated user | Active groups linked to `activity_id` where caller is a member |

---

### 3.1 `GET /messaging/assistant/eligible-activities`
- **`200` response:**
```json
{
  "activities": [
    {
      "id": 101,
      "org_id": 12,
      "org_name": "CESS",
      "title": "Code Sprint 2026",
      "description": "Bring a laptop with Python 3.12+.",
      "status": "PUBLISHED",
      "start_date": "2026-12-26T09:00:00Z",
      "end_date": "2026-12-26T17:00:00Z",
      "registration_close": "2026-12-24T23:59:00Z",
      "venue": "Engineering Hall B201",
      "registration_mode": "individual"
    }
  ]
}
```
- Returns `{"activities": []}` for regular students (never `403`). Excludes `CANCELLED` and `ARCHIVED` activities.

### 3.2 `POST /messaging/groups` (Backward-Compatible Extension)
- **Request:**
```json
{
  "name": "Code Sprint 2026",
  "description": "Official Q&A chat",
  "client_key": "grp-abc123",
  "org_id": 12,
  "activity_ids": [101],
  "enable_assistant": true,
  "assistant_mode": "auto"
}
```
  - All 4 new fields are optional: omitting them creates a plain casual group (`enable_assistant: false`, `activity_ids: []`).
  - When `activity_ids` is non-empty, Core automatically infers `org_id` from the selected activities (you may omit `org_id`, or pass the matching integer `org_id`).
  - `assistant_mode` accepts `"auto" | "mention_only" | "off"` (default `"auto"`).
  - **Idempotency note (`client_key`):** Include `selectedIds`, `enableAssistant`, and `assistantMode` in `create-group.vue`'s `pendingKeyFingerprint` so changing selections generates a fresh `client_key` (reusing a `client_key` with different metadata/activities/mode returns `409`).
- **`201 Created` (or `200 OK` on idempotent replay) response:**
```json
{
  "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
  "name": "Code Sprint 2026",
  "description": "Official Q&A chat",
  "created_at": "2026-12-22T12:00:00Z",
  "active_invite": { "code": "ABCDEFGHJKMN", "max_uses": null, "use_count": 0, "created_at": "2026-12-22T12:00:00Z" },
  "org_id": 12,
  "assistant_enabled": true,
  "agent_sub": "org-12-assistant",
  "assistant_synced": true
}
```
- **Errors:** `400` (`enable_assistant: true` with neither `org_id` nor `activity_ids`, mixed-org `activity_ids`, or cancelled/archived activity), `403` (caller is neither president of that org nor creator of those activities), `409` (`client_key` reused with different fields or `org_id` mismatch).

### 3.3 `GET /messaging/groups/{cid}` (Backward-Compatible Enrichment)
- Adds 5 fields to the existing `GroupDetailResponse`:
```json
{
  "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
  "name": "Code Sprint 2026",
  "description": "Official Q&A chat",
  "created_at": "2026-12-22T12:00:00Z",
  "caller_role": "manager",
  "member_count": 14,
  "active_invite": { "...": "..." },
  "org_id": 12,
  "org_name": "CESS",
  "assistant_enabled": true,
  "agent_sub": "org-12-assistant",
  "linked_activities": [
    {
      "id": 101,
      "org_id": 12,
      "title": "Code Sprint 2026",
      "status": "PUBLISHED",
      "start_date": "2026-12-26T09:00:00Z",
      "end_date": "2026-12-26T17:00:00Z",
      "registration_close": "2026-12-24T23:59:00Z",
      "venue": "Engineering Hall B201",
      "registration_mode": "individual"
    }
  ]
}
```
- Note: `member_count` counts human members only (excludes the assistant agent). Draft activities in `linked_activities` are automatically hidden from non-manager members.

### 3.4 `POST /messaging/groups/{cid}/assistant/enable`
- **Request (`extra="forbid"`):**
```json
{
  "org_id": 12,
  "activity_ids": [101],
  "mode": "auto"
}
```
  - `org_id` is optional if the group already has an `org_id` or `activity_ids` is non-empty.
  - `activity_ids` defaults to `[]`; `mode` defaults to `"auto"`.
- **`200` response:**
```json
{
  "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
  "group_id": "2c8d3f9e-...",
  "org_id": 12,
  "assistant_enabled": true,
  "agent_sub": "org-12-assistant",
  "assistant_synced": true,
  "linked_activities": [ { "...LinkedActivitySummary..." } ]
}
```
- **Errors:** `400` (missing org/activities), `403` (not group manager, or neither org president nor activity creator), `404` (group/org not found), `409` (group already bound to a different organization).

### 3.5 `POST /messaging/groups/{cid}/activities` & `DELETE /messaging/groups/{cid}/activities/{activity_id}`
- **`POST` request (`extra="forbid"`):**
  ```json
  { "activity_id": 101 }
  ```
- **`POST` `200` response:**
  ```json
  {
    "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
    "org_id": 12,
    "linked_activities": [ { "...LinkedActivitySummary..." } ]
  }
  ```
- **`DELETE`:** Empty body (omit `data`); returns **`204 No Content`** (idempotent).
- **Errors:** `400` (cancelled/archived activity), `403` (not manager or not president/creator), `404` (group not found), `409` (cross-organization activity link attempted).

### 3.6 `GET /messaging/groups/{cid}/viewer-statuses`
- **Response headers:** `Cache-Control: no-store`.
- **`200` response:**
```json
{
  "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
  "statuses": [
    {
      "activity_id": 101,
      "title": "Code Sprint 2026",
      "kind": "registered",
      "label": "Registered",
      "detail": "You are registered for this activity"
    }
  ]
}
```
- `kind` values match `PersonalStatusKind` in `src/modules/chat/models/chat.types.ts` 1:1:
  - `'checked-in' | 'check-in-open' | 'registered' | 'waitlist' | 'not-registered'`
- Multi-session / multi-window activities prioritize `'check-in-open'` whenever an active attendance window has not yet been scanned by the viewer (even if an earlier window/session was checked in), and priority activities compute waitlist ranks using the canonical priority allocation order.
- `PENDING_APPROVAL` and `PENDING_PRIORITY` individual registrations map to `kind: 'registered'` with labels `"Pending approval"` / `"Pending allocation"`; non-student/organizer accounts return `kind: 'not-registered'` (`"Organizer / non-student account"`).
- Only covers linked activities with visible status (`PUBLISHED`, `ACTIVE`, `COMPLETED`). Returns `404` for non-members.

### 3.7 `GET /messaging/activities/{activity_id}/groups`
- **`200` response:**
```json
{
  "activity_id": 101,
  "activity_title": "Code Sprint 2026",
  "groups": [
    {
      "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
      "name": "Code Sprint 2026",
      "description": "Official Q&A chat",
      "member_count": 14,
      "assistant_enabled": true
    }
  ]
}
```
- Returns **only** active groups covering `activity_id` where the caller is a current member. Returns `404` for drafts/cancelled/archived activities unless the caller is the creator or org president.

---

## 4. Exact `cams-h5` File Map (Reuse Existing Components)

### Layer 1 — API Constants, Wire DTOs, and HTTP Wrappers
1. **`src/app/core/constants/api.constants.ts`**
   - Add to `MESSAGING_ENDPOINTS`:
     - `ASSISTANT_ELIGIBLE_ACTIVITIES: '/messaging/assistant/eligible-activities'`
     - `GROUP_ASSISTANT_ENABLE: (cid: string) => '/messaging/groups/' + encodeURIComponent(cid) + '/assistant/enable'`
     - `GROUP_ACTIVITIES: (cid: string) => '/messaging/groups/' + encodeURIComponent(cid) + '/activities'`
     - `GROUP_ACTIVITY_ITEM: (cid: string, aid: number) => '/messaging/groups/' + encodeURIComponent(cid) + '/activities/' + aid`
     - `GROUP_VIEWER_STATUSES: (cid: string) => '/messaging/groups/' + encodeURIComponent(cid) + '/viewer-statuses'`
     - `ACTIVITY_GROUPS: (aid: number) => '/messaging/activities/' + aid + '/groups'`
2. **`src/modules/chat/models/chat.models.ts`**
   - Add wire DTOs matching §3 (`LinkedActivitySummaryResponse`, `EligibleActivityResponse`, `EligibleActivitiesResponse`, `EnableAssistantRequest`, `EnableAssistantResponse`, `LinkActivityRequest`, `LinkedActivitiesResponse`, `ViewerActivityStatusResponse`, `ViewerStatusesResponse`, `ActivityGroupItemResponse`, `ActivityGroupsResponse`).
   - Extend `CreateGroupRequest`, `CreateGroupResponse`, and `GroupDetailResponse` with the optional M3 fields (`org_id`, `org_name`, `activity_ids`, `enable_assistant`, `assistant_mode`, `assistant_enabled`, `agent_sub`, `assistant_synced`, `linked_activities`).
3. **`src/modules/chat/api/chat.api.ts`**
   - Add typed methods for the 6 endpoints above (remember: `DELETE .../activities/{aid}` MUST omit `data`!).

### Layer 2 — Domain Types & `ApiChatRepository`
4. **`src/modules/chat/models/chat.types.ts`**
   - Extend `CreateGroupInput`: add optional `orgId?: number`, `enableAssistant?: boolean`, `assistantMode?: AssistantMode`.
   - Extend `ChatGroup`: add `assistantEnabled?: boolean`, `orgNumericId?: number | null`, `orgName?: string | null`.
   - Add `enableAssistant(conversationId: string, input: { orgId?: number; activityIds?: number[]; mode?: AssistantMode }): Promise<void>` on `ChatRepository` (and mirror cleanly in `MockChatRepository`).
5. **`src/modules/chat/data/api/chat.repository.api.ts`**
   - Map `LinkedActivitySummaryResponse` and `EligibleActivityResponse` into `ChatActivity` using a small helper (`dateLabel` formatted from `start_date`/`end_date`, `venue: item.venue ?? 'TBD'`, `orgId: 'org-' + item.org_id`, defaulting `description: ''` when mapping `LinkedActivitySummaryResponse` which omits `description`).
   - Implement `listEditableActivities()` → `GET /messaging/assistant/eligible-activities` (gracefully returning `[]` on `404`/`503`).
   - Update `createGroup(input)` → forward `activity_ids`, `enable_assistant`, `assistant_mode` (and optional `org_id`).
   - Implement `enableAssistant(cid, input)` → `POST /messaging/groups/{cid}/assistant/enable` + emit `conversation-changed`.
   - Implement `linkActivity(cid, activityId)` → `POST /messaging/groups/{cid}/activities` + emit `conversation-changed`.
   - Implement `unlinkActivity(cid, activityId)` → `DELETE /messaging/groups/{cid}/activities/{activityId}` + emit `conversation-changed`.
   - Update `getGroupDetail(cid)`:
     - Populate `group.assistantEnabled = detail.assistant_enabled`, `group.orgNumericId = detail.org_id`, `group.orgName = detail.org_name`, `group.activityIds = detail.linked_activities.map(a => a.id)`.
     - Populate `coveredActivities` from `detail.linked_activities`.
     - If `isLeader`, fetch `linkableActivities` via `listEditableActivities()` and filter to `group.orgNumericId` when already bound to an org so cross-org items are not offered.
     - Only call `/assistant/{settings,knowledge,escalations}` when `detail.assistant_enabled === true` (avoids unnecessary `404`s on casual student groups!).
   - Update `getRoom(cid)`:
     - For group rooms, use `detail.linked_activities` for `room.activities` and `group.activityIds`, and if `detail.linked_activities.length > 0`, fetch `GET /messaging/groups/{cid}/viewer-statuses` best-effort (on error, fall back to `[]` — never break room load!).
     - Only call `/assistant/settings` / `/assistant/knowledge` when `detail.assistant_enabled === true`.
   - Implement `getActivityGroupPreview(activityId)` & `openActivityGroup(activityId)` → call `GET /messaging/activities/{activity_id}/groups` and return the first active group (or `null` if `groups` is empty or `404`).

### Layer 3 — UI Components & Pages
6. **`src/modules/chat/pages/create-group.vue`**
   - Lift the `if (!isMock)` early-return in `load()` (`lines 32-37`) and call `repo.listEditableActivities()` in live mode too.
   - Lift `v-if="isMock"` (`line 152`) to `v-if="isMock || loading || activities.length > 0"` so eligible organizers see the activity picker and an **"Enable Group Assistant"** toggle (auto-enabled when ≥ 1 activity is picked; note that `enable_assistant: true` requires either ≥ 1 selected activity or an explicit `org_id`, and org-wide `activity_ids: []` requires an active org president), while regular students (`activities.length === 0`) keep the clean casual-group form.
   - **Single-org selection guard:** Once 1 activity is selected, dim/disable activities from other `orgId`s with a subtle hint (`Same organization only`).
   - Update `pendingKeyFingerprint` (`line 62`) to include `selectedIds.value.join(',')`, `enableAssistant.value`, and `assistantMode.value`.
   - Pass `activityIds: selectedIds.value`, `enableAssistant: enableAssistant.value`, `assistantMode: assistantMode.value` to `repo.createGroup(...)`.
7. **`src/modules/chat/pages/group-info.vue`**
   - Lift `<LinkedActivities v-if="isMock" />` so `<LinkedActivities>` renders in live mode whenever `isLeader && (coveredActivities.length > 0 || linkableActivities.length > 0)`.
   - When `isLeader && !detail.group.assistantEnabled`:
     - If `linkableActivities.length > 0 || detail.group.orgNumericId`, render a concise **"Enable Group Assistant"** card in the Assistant tab letting the leader pick 1+ org activities (if unbound) and click **Enable assistant** (`repo.enableAssistant(...)`).
     - Otherwise show a muted note (*"Only an organization president or activity creator can enable the assistant for a group."*).
   - Map `403` / `409` on link/unlink/enable to friendly toasts and reload `detail`.
8. **`src/modules/chat/pages/room.vue`**
   - Lift `isMock` on `.activity-bar` (`line 1186`): change `v-if="isMock && !isDirect && coveredActivities.length"` to `v-if="!isDirect && coveredActivities.length"`.
   - Keep `headerSubtitle` (`lines 195-204`) showing assistant mode suffix only when `group?.assistantEnabled` is true (casual groups still display clean `"N members"`).
   - Keep `noticeKind` (`lines 207-213`) returning `'none'` when `!group?.assistantEnabled` so casual groups never show `"No activities linked yet"`.

---

## 5. UniApp & Verification Guardrails

- Follow `cams-h5/AGENTS.md` Android V8 guardrails (no `window.*`, `document.*`, `new URL`, `AbortSignal.timeout`, or `replaceAll` in shared files).
- Run all required checks on a clean diff before handoff:
  ```bash
  npm run type-check
  npm test
  npm run test:push
  npm run build:h5
  ```
- **Required new automated tests in `src/modules/chat/tests/api.repository.test.mjs`:**
  1. `listEditableActivities()` parses eligible activities and degrades to `[]` on `503`.
  2. `createGroup()` sends `activity_ids` / `enable_assistant` / `assistant_mode` when provided and omits them cleanly for casual student groups.
  3. `enableAssistant()`, `linkActivity()`, and `unlinkActivity()` (empty DELETE body) call the exact Core routes and emit `conversation-changed`.
  4. `getRoom()` hydrates `activities` + `viewerStatuses` (`checked-in`, `check-in-open`, `registered`, `waitlist`, `not-registered`), skips `/assistant/*` calls when `assistant_enabled === false`, and degrades cleanly on `viewer-statuses` `503`.
  5. `getActivityGroupPreview()` / `openActivityGroup()` map `GET /messaging/activities/{id}/groups` and return `null` on empty list or `404`.

---

## 6. Ready-to-Use Prompt for `cams-h5` M3 Implementation

> Implement the M3 assistant enablement, linked activities, private viewer status bar, and activity-group card wiring in `~/Projects/cams-h5` (branch from `grp-h5-assistant` atop the M2 Leader Panel wiring). First read `~/Projects/campusly-ai-engine/docs/guides/frontend-m3-group-assistant-guide.md` and `cams-h5/AGENTS.md`. Do not duplicate existing components or call `campusly-ai-engine` directly. Specifically: add the 6 M3 Core endpoints to `api.constants.ts`, `chat.models.ts`, `chat.api.ts`, `chat.types.ts`, and `chat.repository.api.ts` (keeping `MockChatRepository` in sync); update `create-group.vue` to load eligible activities, enforce single-org selection, pass `activity_ids`/`enable_assistant`/`assistant_mode`, and include them in `pendingKeyFingerprint`; update `group-info.vue` to lift `<LinkedActivities />` out of `isMock`, add the **"Enable Group Assistant"** card for eligible leaders on non-assistant groups, and avoid calling `/assistant/*` proxy routes on casual non-assistant groups; update `room.vue` to lift `.activity-bar` out of `isMock` backed by `GET /messaging/groups/{cid}/viewer-statuses` with graceful fallback and hide assistant banners on casual groups; wire `getActivityGroupPreview`/`openActivityGroup` for `activity-group-card.vue`. Add unit tests in `src/modules/chat/tests/api.repository.test.mjs` and verify with `npm run type-check`, `npm test`, `npm run test:push`, and `npm run build:h5`. Do not push, merge, or edit `CAMS` or `campusly-ai-engine`.
