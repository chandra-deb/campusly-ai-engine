# Frontend Implementation Guide: M2 Leader Panel & Inline `Remembered · Undo` (`cams-h5`)

**Target repository:** `cams-h5` (base branch `development`, create a task branch/worktree before editing)
**Backend contracts:** [Engine API Contract (`m2-verified`)](../contracts/engine-api.md) · [M2 Decisions](../decisions/m2-leader-panel.md)
**Applies to:** Group Assistant Leader Panel (`Group Info → Assistant` tab) and leader-only inline **`Remembered · Undo`** in `room.vue`.

---

## 1. Scope & Non-Goals

### In scope (build and test now)
1. **Live API client & repository wiring** in `cams-h5/src/modules/chat/` for all 9 M2 Leader Panel & settings endpoints via Campusly Core (`CAMS`) proxy routes.
2. **Leader Panel UI updates** on top of the **existing** components under `src/modules/chat/components/leader-panel/` and `src/modules/chat/pages/group-info.vue`:
   - **Conflicts:** 1-tap resolution (`choose_item` / `confirm_core`), cross-group sibling item badges/redaction, and a **post-resolve editable clarification card** replacing the old `"Post clarification in chat"` auto-post checkbox.
   - **Open questions:** list, jump to message in chat, dismiss.
   - **What the assistant knows:** list active local items, add/edit manual items (with `topic` + `statement` + `status` + optional `activityId`), distinguish chat-sourced vs. manual items, and remove items.
   - **Assistant settings:** mode (`auto` / `mention_only` / `off`) and pause presets (`1h` / `4h` / `Until tomorrow` / `Resume now`), plus live header/banner status in `room.vue`.
3. **Leader-only inline `Remembered · Undo`** in `src/modules/chat/pages/room.vue` + `message-bubble.vue` enabled in **both** `mock` and `api` modes.
4. **Mock parity & automated tests** (`MockChatRepository` updated to the same `ResolveConflictResult` contract; new unit tests in `api.repository.test.mjs` and `chat.repository.test.mjs`).

### Explicitly out of scope (leave behind existing gates for later M3/M4 work)
- **Linked activities CRUD** (`linkActivity` / `unlinkActivity` / `create-group.vue` activity picker) — keep gated until CAMS activity-linking endpoints ship.
- **Private viewer top activity status bar** (`room.vue` `viewerStatuses`) — separate CAMS student-status endpoint.
- **DM `Draft reply` and post-send save-to-knowledge prompt** (`room.vue` `canDraftReply` / `postSendPrompt`) — M4.
- **Push notifications & inbox escalation badge polling** — separate M3 `webpushr_service` work.

---

## 2. Architecture & Trust Boundaries

```text
cams-h5 (User Session JWT)
   │  HTTPS /api/messaging/groups/{conversation_id}/assistant/*
   ▼
Campusly Core (CAMS)
   │  1. Authenticates Campusly user session
   │  2. Resolves conversation_id -> group_id & verifies caller is a group leader (manager)
   │  3. Mints short-lived Core->AI Ed25519 JWT (aud: campusly-ai-v1, actor_id: user.id)
   ▼
campusly-ai-engine (/v1/groups/{group_id}/*)   [frozen at m2-verified]
```

**Hard rules for `cams-h5`:**
- **Never call `campusly-ai-engine` directly** from H5 and never embed AI Engine URLs or service tokens in H5.
- **Identify rooms by `conversationId` (UUID)** in every Core URL, matching existing `MESSAGING_ENDPOINTS.GROUP(cid)`. Core maps `conversation_id → group_id` internally.
- **AI outages never break chat:** If Core returns `404`, `501`, or `503` on `/assistant/*` routes (AI Engine offline, not enabled for the group, or CAMS proxy not yet deployed), `getRoom()` and `getGroupDetail()` **must succeed** with chat messages, members, invites, and the **Group** tab fully functional. Render a clean non-blocking `"Assistant unavailable right now"` state inside the **Assistant** tab and hide inline `Remembered · Undo` chips gracefully.
- **Leader-only access:** Non-leaders (`isLeader === false`) must **not** call `/assistant/knowledge`, `/assistant/escalations`, or `/assistant/conflicts/*` (Core returns `403`). Only fetch leader knowledge/escalations when `isLeader === true`. (`GET .../assistant/settings` may be readable by any group member for the header/paused banner; if `403`/`404`/`503`, degrade cleanly to no banner.)

---

## 3. Frozen `H5 → Core (CAMS)` Proxy Contract

All paths below are relative to `API_CONFIG.BASE_URL` (e.g. `/api`), extending `MESSAGING_ENDPOINTS` in `src/app/core/constants/api.constants.ts`. Request/response JSON bodies mirror [docs/contracts/engine-api.md](../contracts/engine-api.md) 1:1.

### Endpoint Table

| Endpoint (under `API_CONFIG.BASE_URL`) | Method | Who | Mirrors AI Engine Route |
| --- | --- | --- | --- |
| `/messaging/groups/{cid}/assistant/settings` | `GET` | Group member | `GET /v1/groups/{gid}/settings` |
| `/messaging/groups/{cid}/assistant/settings` | `PATCH` | Leader only | `PATCH /v1/groups/{gid}/settings` |
| `/messaging/groups/{cid}/assistant/knowledge` | `GET` | Leader only | `GET /v1/groups/{gid}/knowledge` |
| `/messaging/groups/{cid}/assistant/knowledge` | `POST` | Leader only | `POST /v1/groups/{gid}/knowledge` |
| `/messaging/groups/{cid}/assistant/knowledge/{item_id}` | `PATCH` | Leader only | `PATCH /v1/groups/{gid}/knowledge/{item_id}` |
| `/messaging/groups/{cid}/assistant/knowledge/{item_id}` | `DELETE` | Leader only | `DELETE /v1/groups/{gid}/knowledge/{item_id}` |
| `/messaging/groups/{cid}/assistant/escalations` | `GET` | Leader only | `GET /v1/groups/{gid}/escalations` |
| `/messaging/groups/{cid}/assistant/escalations/{esc_id}/dismiss` | `POST` | Leader only | `POST /v1/groups/{gid}/escalations/{esc_id}/dismiss` |
| `/messaging/groups/{cid}/assistant/conflicts/{conflict_id}/resolve` | `POST` | Leader only | `POST /v1/groups/{gid}/conflicts/{conflict_id}/resolve` |

### Request & Response Payloads

#### 3.1 Settings (`GET` / `PATCH /messaging/groups/{cid}/assistant/settings`)
- **`PATCH` request** (at least one field required; `extra="forbid"`):
  ```json
  { "mode": "mention_only" }
  ```
  ```json
  { "paused_until": "2026-12-22T14:00:00.000Z" }
  ```
  ```json
  { "paused_until": null }
  ```
  - **Important:** `paused_until` MUST be a timezone-aware ISO-8601 string (e.g. `.toISOString()` with `Z`) or `null` to resume. Never send `mode: null`, an empty `{}`, or `pauseMinutes` on the wire (convert `pauseMinutes` to `paused_until` inside `ApiChatRepository` using `this.clock.wallNowMs()`).
- **`200` response:**
  ```json
  {
    "group_id": "grp-code-sprint",
    "mode": "auto",
    "paused_until": "2026-12-22T14:00:00Z",
    "is_paused": true
  }
  ```

#### 3.2 Knowledge List (`GET /messaging/groups/{cid}/assistant/knowledge`)
- **Query params:** optional `source_message_id` (UUID), `activity_id` (int `>= 1`), `status` (`"answer" | "pending"`), `limit` (`1..200`, default `100`), `cursor` (int `>= 1`, keyset pagination `id > cursor`).
- **`200` response** (active local items only, ordered by `id ASC`):
  ```json
  {
    "items": [
      {
        "id": 42,
        "org_id": "org-cess",
        "group_id": "grp-code-sprint",
        "activity_id": 101,
        "topic": "laptop",
        "statement": "Bring a laptop with Python 3.12+ installed.",
        "status": "answer",
        "source_kind": "chat",
        "source_message_id": "550e8400-e29b-41d4-a716-446655440000",
        "source_seq": 12,
        "author_sub": "u-chandra",
        "stated_at": "2026-12-22T10:00:00Z",
        "created_at": "2026-12-22T10:00:01Z"
      }
    ],
    "next_cursor": null
  }
  ```
  - When `source_kind === "manual"`, `source_message_id` and `source_seq` are `null`.

#### 3.3 Manual Knowledge Create (`POST /messaging/groups/{cid}/assistant/knowledge`)
- **Request (`extra="forbid"`):**
  ```json
  {
    "topic": "parking",
    "statement": "Free parking is available at Lot C.",
    "status": "answer",
    "activity_id": 101
  }
  ```
  - `topic` (`1..120` chars trimmed, required), `statement` (`1..1000` chars trimmed, required), `status` (`"answer" | "pending"`, default `"answer"`), `activity_id` (optional int `>= 1` or `null`). Do **not** send `author_sub` from H5 — Core sets `actor_id` in the JWT.
- **`201 Created` response:** single knowledge item object (same shape as `items[]` above, with `source_kind: "manual"`, `source_message_id: null`, `source_seq: null`).

#### 3.4 Knowledge Edit / Supersede (`PATCH /messaging/groups/{cid}/assistant/knowledge/{item_id}`)
- **Request (`extra="forbid"`):** at least one of `topic`, `statement`, `status`, or `activity_id` (`null` clears activity link to group-wide). Never send `null` for `topic`, `statement`, or `status`.
- **`200` response:**
  ```json
  {
    "item": { "...new manual KnowledgeItem..." },
    "superseded_item_id": 42,
    "closed_conflict_ids": [7]
  }
  ```
  - Note: editing supersedes item `42` with a **new item ID** (`item.id`) and automatically closes any org-wide conflicts referencing `42`. Always refresh/replace by `superseded_item_id` (and refresh conflicts if `closed_conflict_ids.length > 0`).
- **Errors:** `404 {"error": "knowledge_not_found"}`, `409 {"error": "knowledge_inactive"}` (already edited/removed by another leader).

#### 3.5 Knowledge Remove / Inline Undo (`DELETE /messaging/groups/{cid}/assistant/knowledge/{item_id}`)
- **Body:** empty (do not send a JSON body).
- **`204 No Content`:** removed (idempotent if already removed). Automatically reconciles orphaned org-wide conflicts server-side (`closed_reason: "item_removed"`).
- **Errors:** `404 {"error": "knowledge_not_found"}`, `409 {"error": "knowledge_inactive"}` (item was already superseded by a newer edit — refresh room/panel).

#### 3.6 Escalations List (`GET /messaging/groups/{cid}/assistant/escalations`)
- **Query params:** optional `status` (`"open" | "closed" | "all"`, default `"open"`), `limit` (`1..200`, default `100`).
- **`200` response** (`questions` and `conflicts` cleanly separated):
  ```json
  {
    "questions": [
      {
        "id": 10,
        "group_id": "grp-code-sprint",
        "kind": "question",
        "status": "open",
        "message_id": "550e8400-e29b-41d4-a716-446655440010",
        "message_seq": 15,
        "asker_sub": "u-student1",
        "activity_id": 101,
        "topic": "java eligibility",
        "closed_reason": null,
        "closed_by": null,
        "created_at": "2026-12-22T11:00:00Z",
        "closed_at": null
      }
    ],
    "conflicts": [
      {
        "id": 11,
        "group_id": "grp-code-sprint",
        "kind": "conflict",
        "conflict_type": "leader_vs_leader",
        "status": "open",
        "message_id": "550e8400-e29b-41d4-a716-446655440011",
        "message_seq": 22,
        "activity_id": 101,
        "topic": "venue",
        "knowledge_item_ids": [4, 5],
        "items": [
          {
            "id": 4,
            "group_id": "grp-code-sprint",
            "is_local": true,
            "activity_id": 101,
            "topic": "venue",
            "statement": "Room B201",
            "status": "answer",
            "is_active": true,
            "source_kind": "chat",
            "source_message_id": "550e8400-e29b-41d4-a716-446655440004",
            "source_seq": 8,
            "author_sub": "u-radha",
            "stated_at": "2026-12-22T09:00:00Z"
          },
          {
            "id": 5,
            "group_id": "grp-cess-members",
            "is_local": false,
            "activity_id": 101,
            "topic": "venue",
            "statement": "Main Auditorium A101",
            "status": "answer",
            "is_active": true,
            "source_kind": "chat",
            "source_message_id": null,
            "source_seq": null,
            "author_sub": "u-krishna",
            "stated_at": "2026-12-22T09:30:00Z"
          }
        ],
        "conflict_details": {
          "summary": "Room B201 vs Main Auditorium A101",
          "leader_quote": "Main Auditorium A101",
          "leader_message_id": "550e8400-e29b-41d4-a716-446655440011",
          "leader_name": "Krishna Roy",
          "core_field": null,
          "core_value": null
        },
        "resolution": null,
        "closed_reason": null,
        "closed_by": null,
        "created_at": "2026-12-22T11:05:00Z",
        "closed_at": null
      }
    ]
  }
  ```
  - Note: For `conflict_type === "leader_vs_core"`, `items` may be empty (`[]`) and `conflict_details` carries `core_field`, `core_value`, `leader_quote`, `leader_name`, and `summary`.

#### 3.7 Escalation Dismiss (`POST /messaging/groups/{cid}/assistant/escalations/{esc_id}/dismiss`)
- **Body:** empty.
- **`200` response:** `{ id, group_id, kind, status: "closed", closed_reason: "dismissed", closed_at, closed_by }` (idempotent if already dismissed).
- **Errors:** `404 {"error": "escalation_not_found"}`, `409 {"error": "escalation_already_closed"}`.

#### 3.8 1-Tap Conflict Resolve (`POST /messaging/groups/{cid}/assistant/conflicts/{conflict_id}/resolve`)
- **Request (discriminated by `action`, `extra="forbid"`):**
  - Leader-vs-leader: `{ "action": "choose_item", "winning_item_id": 4 }`
  - Leader-vs-Core: `{ "action": "confirm_core" }` (never send `winning_item_id` with `confirm_core`!)
- **`200` response (strictly DB-only — backend never auto-posts to chat):**
  ```json
  {
    "conflict_id": 11,
    "group_id": "grp-code-sprint",
    "status": "closed",
    "closed_reason": "resolved",
    "closed_at": "2026-12-22T12:00:00Z",
    "closed_by": "u-chandra",
    "resolution": {
      "action": "choose_item",
      "winning_item_id": 4,
      "superseded_item_ids": [],
      "removed_item_ids": [],
      "unchanged_foreign_item_ids": [5]
    },
    "clarification_suggestion": "Quick update on venue: Room B201",
    "closed_related_conflict_ids": []
  }
  ```
- **Errors:** `404 {"error": "conflict_not_found"}`, `409` with `error` in `conflict_already_closed | core_conflict_requires_confirm_core | not_a_core_conflict | invalid_winning_item | winning_item_inactive`.

---

## 4. Exact `cams-h5` File Map (Reuse Existing Shell — Do Not Duplicate)

Most of the UI already exists in `cams-h5/src/modules/chat/` behind `isMock` guards and `// TODO(F8)` repository stubs. Upgrade these exact files:

### Layer 1 — API Constants, Wire Models, and HTTP Client
1. **`src/app/core/constants/api.constants.ts`**
   - Extend `MESSAGING_ENDPOINTS` with the 6 assistant endpoint builders (`GROUP_ASSISTANT_SETTINGS`, `GROUP_ASSISTANT_KNOWLEDGE`, `GROUP_ASSISTANT_KNOWLEDGE_ITEM`, `GROUP_ASSISTANT_ESCALATIONS`, `GROUP_ASSISTANT_ESCALATION_DISMISS`, `GROUP_ASSISTANT_CONFLICT_RESOLVE`).
2. **`src/modules/chat/models/chat.models.ts`**
   - Add strict wire DTO interfaces mirroring §3 (`AssistantSettingsResponse`, `UpdateAssistantSettingsRequest`, `AssistantKnowledgeItemResponse`, `AssistantKnowledgeListResponse`, `CreateAssistantKnowledgeRequest`, `UpdateAssistantKnowledgeRequest`, `UpdateAssistantKnowledgeResponse`, `AssistantQuestionEscalationResponse`, `AssistantConflictItemResponse`, `AssistantConflictEscalationResponse`, `AssistantEscalationsResponse`, `DismissEscalationResponse`, `ResolveConflictRequest`, `ResolveConflictResponse`).
3. **`src/modules/chat/api/chat.api.ts`**
   - Add typed methods to `CoreMessagingApi` and default exports wrapping `request<T>(...)` for all 9 routes.
   - **Empty-body rule:** `DELETE .../knowledge/{id}` and `POST .../dismiss` MUST omit `data` (never send `data: {}`).

### Layer 2 — Domain Types & Repositories
4. **`src/modules/chat/models/chat.types.ts`**
   - `KnowledgeItem`: add `sourceKind?: 'chat' | 'manual'`.
   - `KnowledgeInput`: keep `topic?: string`, `statement: string`, `status: KnowledgeStatus`, `activityId?: number | null` (allow `null` so PATCH can clear `activity_id` to group-wide!).
   - `ConflictOption`: add `isLocal?: boolean`, `isActive?: boolean`, `sourceKind?: 'chat' | 'manual'`.
   - `ResolveConflictInput`: align cleanly to:
     ```ts
     export type ResolveConflictInput =
       | { action: 'choose_item'; winningItemId: string }
       | { action: 'confirm_core' };
     ```
   - Add `ResolveConflictResult`:
     ```ts
     export interface ResolveConflictResult {
       conflictId: string;
       clarificationSuggestion: string;
       unchangedForeignItemIds: string[];
       closedRelatedConflictIds: string[];
     }
     ```
   - Update `ChatRepository.resolveConflict(...)` return type from `Promise<void>` to `Promise<ResolveConflictResult>`.
   - Add `assistantUnavailable?: boolean` on `ChatGroupDetail` (and optionally `ChatRoom`) so the UI distinguishes "no conflicts/knowledge" from "assistant service unavailable (`503`)".
5. **`src/modules/chat/data/api/chat.repository.api.ts`**
   - Hydrate assistant data in `getRoom(conversationId)` (for groups: fetch `settings` best-effort; if `isLeader`, fetch active `knowledge` via `GET .../assistant/knowledge` so `room.knowledge` powers inline `Remembered · Undo`).
   - Hydrate assistant data in `getGroupDetail(conversationId)` (fetch `settings` best-effort; if `isLeader`, fetch `knowledge` + `escalations?status=open` in parallel via `Promise.all`).
   - **Author / asker display name resolution:** AI Engine returns `author_sub` and `asker_sub` (UUID strings). Collect all unique `author_sub` / `asker_sub` IDs from `knowledge`, `questions`, and `conflicts[].items`, resolve them through the existing `principalCache` / `resolveMessagingPrincipals` batch helper in `ApiChatRepository`, and fall back to `conflict_details.leader_name` or `'Organizer'` / `'Member'` if unresolved.
   - **Question text mapping:** `AssistantQuestionEscalationResponse` stores `topic`, `message_id`, and `message_seq`. If `message_id` is present in `roomMessagesByRoom`, use its text; otherwise fall back cleanly to `topic` (never display raw UUIDs).
   - **Conflict mapping:**
     - `conflict_type === 'leader_vs_core'` → `kind: 'leader-vs-core'`, `coreField`, `coreValue`, `summary`.
     - `conflict_type === 'leader_vs_leader'` → `kind: 'leader-vs-leader'`, map each `items[]` entry to `ConflictOption` with `id: String(item.id)`, `label: authorName`, `value: item.statement`, `messageId: item.source_message_id ?? undefined`, `isLocal: item.is_local`, `isActive: item.is_active`, `sourceKind: item.source_kind`.
   - Replace the `// TODO(F8)` no-op methods (`updateAssistantSettings`, `addKnowledge`, `updateKnowledge`, `removeKnowledge`, `resolveConflict`, `dismissOpenQuestion`) with live Core proxy calls + `this.emit({ type: 'conversation-changed', conversationId })`.
   - **Pagination loop for `GET .../knowledge`:** Follow `next_cursor` (bounded to e.g. 5 pages / 1000 items max) or pass `limit=200` so leaders in busy groups never miss items for Undo matching.
   - **Pause conversion:** In `updateAssistantSettings`, if `input.pauseMinutes !== undefined` and `input.pauseMinutes !== null`, compute `paused_until = new Date(this.clock.wallNowMs() + input.pauseMinutes * 60_000).toISOString()`.
6. **`src/modules/chat/data/mock/chat.mock.ts`**
   - Update `MockChatRepository.resolveConflict` to accept the new `ResolveConflictInput` union and return a matching `ResolveConflictResult` with a template `clarificationSuggestion` (and remove auto-posting inside the mock so mock and live UX match 100%!).

### Layer 3 — UI Components & Pages (Required UX Deltas)
7. **`src/modules/chat/components/leader-panel/conflicts.vue`**
   - **Remove** the `"Post clarification in chat"` checkbox (`clarify` state + `postClarification` emit argument).
   - Update `@resolve` emit to emit the typed action:
     - Leader-vs-Core `"Keep activity page"` button → `emit('resolve', question, { action: 'confirm_core' })`
     - Leader-vs-leader option card → `emit('resolve', question, { action: 'choose_item', winningItemId: option.id })`
   - **Cross-group & inactive option display:**
     - When `option.isLocal === false`, render a subtle muted badge (`From another org group`) and do **not** show an in-room message jump link.
     - When `option.isActive === false`, dim the option and disable click (`Inactive`).
   - Disable action buttons while `busy === true` to prevent double-taps.
8. **`src/modules/chat/pages/group-info.vue`**
   - **Lift the M2 `isMock` gates (keep Linked Activities gated if M3 activity-linking isn't live yet):**
     - Show the **Group / Assistant** tab bar (`line 663`) and the Assistant status summary row (`line 685`) for leaders in live mode (`v-if="isLeader"`).
     - Inside the Assistant tab (`line 826`), remove the `v-if="isMock"` wrapper around `ConflictsPanel`, `OpenQuestionsPanel`, `KnowledgeList`, and `AssistantSettings` (keep `<LinkedActivities v-if="isMock" ... />` until activity linking ships).
     - When `detail.assistantUnavailable === true`, render a clean muted status card (`"Assistant is temporarily unavailable. Group chat continues normally."`) with a Retry button.
   - **Post-resolve editable clarification sheet (new UX):**
     - After `repo.resolveConflict(...)` succeeds and returns `result`:
       - If `result.unchangedForeignItemIds.length > 0`, show a concise helper note inside the sheet (or toast): *"Resolved in this group. Sibling group knowledge was left unchanged."*
       - Open a `ChatSheet` titled **"Post a clarification? (optional)"** pre-filled with a `<textarea>` bound to `result.clarificationSuggestion`, with two buttons:
         1. **"Send to group"** → calls `repo.sendMessage({ conversationId, text })` (sent as the leader's own human message, respecting "no closed-loop bot replies"!) and toasts `"Clarification sent"`.
         2. **"Done without posting"** → closes the sheet immediately.
   - **Add / Edit Knowledge sheet (`lines 946-983`):**
     - Add a required **`Topic`** `<input>` (e.g., placeholder `"e.g. Laptop, Parking, Certificates"`, `maxlength="120"`) above the `Statement` `<textarea>`.
     - Validate both `topic.trim()` and `statement.trim()` before submit (prevents `422`).
     - When `coveredActivities.length > 0`, include a **`General (this group)`** chip (`knowledgeActivityId = null`) alongside activity chips so leaders can clear `activity_id: null` when editing.
   - **Concurrency `409` error handling in `runAction()`:**
     - Map M2 error codes cleanly via `extractErrorInfo(error)`:
       - `conflict_already_closed` → toast `"This conflict was already resolved"`, reload `detail`.
       - `escalation_already_closed` → toast `"Already handled"`, reload `detail`.
       - `knowledge_inactive` → toast `"This item was already updated or removed"`, reload `detail`.
       - `winning_item_inactive` → toast `"That option is no longer active"`, reload `detail`.
       - `403` / `forbidden` → toast `"Only group leaders can change assistant settings"`, reload `detail`.
       - `503` → toast `"Assistant is temporarily unavailable"`.
9. **`src/modules/chat/components/leader-panel/knowledge-list.vue`**
   - Display the item's **`topic`** pill/label alongside the status badge (`Answer` / `Not decided`).
   - Show `"Added manually"` (muted) when `item.sourceKind === 'manual'` and omit `"View source"` whenever `!item.sourceMessageId`.
10. **`src/modules/chat/pages/room.vue`**
    - **Enable inline `Remembered · Undo` in live mode (`line 1309`):**
      - Change `:remembered="isMock && isLeader && knowledgeByMessage.has(item.message.id)"` to `:remembered="isLeader && knowledgeByMessage.has(item.message.id)"`.
      - **Multi-item safety:** One leader message can produce more than one active knowledge item. Map `sourceMessageId → KnowledgeItem[]` (array) so tapping **Undo** removes every active item sourced from that message (via `Promise.all` or sequential `repo.removeKnowledge`), handles `409 knowledge_inactive` by refreshing room knowledge, and removes the chip cleanly once complete.
    - **Enable live assistant status notice (`lines 208, 1209`):**
      - When `room.conversation.assistantMode === 'off'` or `room.conversation.assistantPaused === true` (and `!room.assistantUnavailable`), show the existing compact `assistant-notice` banner in live mode too, with the leader's `"Resume"` button wired to `repo.updateAssistantSettings(conversationId, { pausedUntil: null })`.
    - **Refresh leader knowledge when new messages arrive:** When a leader sends a message or a message is recalled (`message-recalled`), refresh `room.knowledge` best-effort (debounced or on `conversation-changed` / after a short delay when the leader posts) so newly learned items surface `Remembered · Undo` and recalled messages drop the chip immediately.

---

## 5. UniApp & Engineering Guardrails

- **Android `app-plus` V8 parity:** Do **not** use browser-only globals (`new URL(...)`, `window`, `document`, `AbortSignal.timeout`) in shared repository/model/util code. Follow existing patterns in `chat.repository.api.ts`.
- **Keep `extra="forbid"` strict:** Never send undocumented properties in `POST` or `PATCH` payloads to Core/AI Engine.
- **No `any` leaks or suppressed TS errors:** `npm run type-check` (`vue-tsc --noEmit`) must pass with 0 errors.
- **Keep `MockChatRepository` working:** Existing mock-mode tests (`chat.repository.test.mjs`, `assistant-engine.test.mjs`) must stay green so demo previews remain usable.

---

## 6. Verification Checklist (in `cams-h5`)

Run all three commands on a clean diff before handoff:

```bash
npm run type-check
npm test
npm run build:h5
```

### Required new automated tests in `src/modules/chat/tests/api.repository.test.mjs`
1. **Settings GET/PATCH:** reads `mode`/`paused_until`/`is_paused`; converts `pauseMinutes: 60` into UTC ISO `paused_until`; clears pause with `paused_until: null`; degrades gracefully on `503` without breaking `getRoom()` or `getGroupDetail()`.
2. **Knowledge CRUD & Undo:** lists local items (follows `next_cursor`), creates manual item with `topic` + `statement`, edits via `PATCH` (replacing superseded item ID and emitting refresh), deletes via `DELETE` with empty body, and populates `room.knowledge` only when `isLeader === true`.
3. **Escalations & cross-group redaction:** separates `questions` and `conflicts`, resolves author/asker names via principal cache, maps `leader_vs_leader` vs `leader_vs_core`, preserves `isLocal: false` with `messageId: undefined` for sibling items, and calls `POST .../dismiss` with empty body.
4. **1-tap Conflict Resolve:** sends `{ action: 'choose_item', winning_item_id }` or `{ action: 'confirm_core' }`, returns `ResolveConflictResult` (`clarificationSuggestion`, `unchangedForeignItemIds`), and never auto-sends a chat message.
5. **Concurrency `409` propagation:** surfaces backend error code (`conflict_already_closed`, `knowledge_inactive`, `winning_item_inactive`) cleanly so `group-info.vue` / `room.vue` can toast and refresh.

---

## 7. Ready-to-Use Prompt for `cams-h5` Implementation

> Implement the M2 Leader Panel & inline `Remembered · Undo` frontend wiring in `~/Projects/cams-h5` (branch from `development` in a new task branch/worktree). First read `~/Projects/campusly-ai-engine/docs/guides/frontend-leader-panel-guide.md` and `~/Projects/campusly-ai-engine/docs/contracts/engine-api.md`. Reuse and upgrade the existing components under `src/modules/chat/` (`api.constants.ts`, `chat.models.ts`, `chat.api.ts`, `chat.types.ts`, `chat.repository.api.ts`, `chat.mock.ts`, `conflicts.vue`, `knowledge-list.vue`, `group-info.vue`, `room.vue`) — do not duplicate components or call `campusly-ai-engine` directly. Specifically: wire all 9 `/messaging/groups/{cid}/assistant/*` Core proxy endpoints with graceful `404`/`503` degradation, replace the auto-post checkbox in `conflicts.vue` with the post-resolve editable `clarificationSuggestion` sheet in `group-info.vue`, add the required `Topic` input and `General` activity chip to the Add/Edit Knowledge sheet, display cross-group sibling item badges without message jump links, enable leader-only inline `Remembered · Undo` in `room.vue` for live mode (handling multiple items per message and `409` refresh), and keep `MockChatRepository` in sync. Add unit tests in `src/modules/chat/tests/api.repository.test.mjs` and verify with `npm run type-check`, `npm test`, and `npm run build:h5`. Do not push, merge, or edit `CAMS` or `campusly-ai-engine`.
