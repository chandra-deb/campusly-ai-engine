# Frontend Implementation Guide: M4 DM `Draft reply` & Save-to-Knowledge (`cams-h5`)

**Target repository:** `cams-h5` (branch from `grp-h5-assistant` after M3b lands)
**Backend contracts:** [Engine API Contract (`M4a`)](../contracts/engine-api.md) · [M4a Decisions](../decisions/m4a-draft-recheck-hardening.md)
**Applies to:** 1-to-1 direct message (`kind === 'direct'`) conversations in `room.vue` for users who lead at least one assistant-enabled group.

---

## 1. Scope & UX Rules

1. **Leader discovery (`GET /api/messaging/assistant/led-groups`):**
   - Call once when entering a direct message room (or lazily on chat bootstrap) to populate `listLedGroups()`.
   - When `ledGroups.length > 0`, show the inline **`Draft reply`** action on incoming student DM messages (and in the message long-press menu).
   - When `ledGroups.length === 0` (students, non-leaders, or casual-group-only managers), hide the Draft reply action completely and never call `POST /api/messaging/assistant/draft-reply`.
2. **Drafting a reply (`POST /api/messaging/assistant/draft-reply`):**
   - Sends only the selected DM `message_text` plus up to 10 preceding turns (`recent_messages`, each `{ sender_role: 'student' | 'leader', text }`) and an optional `activity_id` hint.
   - **Privacy boundary:** AI Engine never joins, reads, or posts in 1-to-1 DMs. The draft is returned only to the leader, who edits and sends it as their own human message via Messaging.
   - **Timeout budget:** use a `30s` client timeout (AI Engine LLM deadline `<= 20s` < Core read timeout `25s` < H5 `30s`). Do not auto-retry `POST .../draft-reply` on timeout or `503`.
3. **Handling every `outcome` cleanly:**
   - `answer` / `undecided` / `public-only`: pre-fill the DM composer with `draft_text` and display a compact removable source chip showing `source_label` (e.g. `"Chandra · 13 Dec · Code Sprint 2026"` or `"From Code Sprint 2026"`).
   - `confirming`: show a non-blocking banner/sheet with `note` (`"Sources conflict on this topic — check the Leader Panel before replying."`); do not pre-fill a conflicting answer.
   - `ambiguous`: show `note` explaining which activities matched so the leader can narrow or reply manually.
   - `unanswered`: show a brief toast/banner with `note` (`"No matching activity details or group knowledge found."`) and record `lastDraftCanSave = true` with `save_targets`.
   - `decline`: show `note` (`"Cannot share another student's private status or non-public data."`); do **not** offer save-to-knowledge.
4. **Optional post-send "Save to group knowledge" prompt:**
   - When `can_save_to_knowledge === true` (e.g. after an `unanswered`, `ambiguous`, or `undecided` draft) and the leader manually types and sends an answer in that DM, offer a lightweight one-tap snackbar/sheet: **"Save this answer to group knowledge?"**
   - Let the leader pick the target group from `save_targets` (defaulting to the only group when `save_targets.length === 1`), enter/edit a short `topic`, optionally pick a linked `activity_id`, and save via the **existing M2 endpoint**:
     `POST /api/messaging/groups/{target.conversation_id}/assistant/knowledge` with `{ topic, statement: sentText, status: 'answer', activity_id }`.
   - Never auto-save without explicit leader tap.

---

## 2. Frozen `H5 → Core (CAMS)` Contract

All endpoints live under `API_CONFIG.BASE_URL` (e.g. `/api`) and return `Cache-Control: no-store` on both success and error responses.

### 2.1 `GET /messaging/assistant/led-groups`
- **Auth:** normal Campusly user session JWT.
- **`200 OK`:**
```json
{
  "groups": [
    {
      "group_id": "550e8400-e29b-41d4-a716-446655440000",
      "conversation_id": "550e8400-e29b-41d4-a716-446655440001",
      "name": "Code Sprint 2026",
      "org_id": 12,
      "org_name": "CESS",
      "activity_ids": [101]
    }
  ]
}
```
- Returns only active, assistant-enabled groups where the caller is currently a live Messaging `manager` (with publicly visible `activity_ids`). Returns `{"groups": []}` for students/non-leaders.
- **Degradation:** if Core returns `503` (Messaging/AI temporarily unavailable), treat as `groups: []` so DM chat continues normally.

### 2.2 `POST /messaging/assistant/draft-reply`
- **Auth:** normal Campusly user session JWT.
- **Request (`extra="forbid"` — do NOT send `org_id`, `group_id`, or peer user IDs):**
```json
{
  "message_text": "Can we submit in Java for Code Sprint?",
  "recent_messages": [
    { "sender_role": "student", "text": "Hi! Quick question about Code Sprint" }
  ],
  "activity_id": 101
}
```
  - `message_text`: required non-blank string, `1..2000` chars.
  - `recent_messages`: optional array (`0..10` items); each `{ sender_role: "student" | "leader", text: 1..1000 chars }`. Omit recalled/empty messages and keep chronological order (oldest → newest).
  - `activity_id`: optional positive integer (`>= 1`) or omit/`null`.
- **`200 OK`:**
```json
{
  "outcome": "answer",
  "draft_text": "Yes — Java submissions are fine for Code Sprint 2026.",
  "note": null,
  "source_label": "Chandra · 13 Dec · Code Sprint 2026",
  "sources": [
    {
      "kind": "knowledge",
      "label": "Chandra · 13 Dec · Code Sprint 2026",
      "activity_id": 101,
      "group_id": "550e8400-e29b-41d4-a716-446655440000"
    }
  ],
  "topic": "submission language",
  "activity_id": 101,
  "can_save_to_knowledge": false,
  "save_targets": [
    {
      "group_id": "550e8400-e29b-41d4-a716-446655440000",
      "conversation_id": "550e8400-e29b-41d4-a716-446655440001",
      "name": "Code Sprint 2026",
      "org_id": 12,
      "org_name": "CESS",
      "activity_ids": [101]
    }
  ]
}
```
- **Error mapping:**
  - `403 {"error": "not_a_group_leader"}` → hide Draft reply action and toast `"Only group leaders can draft replies"`.
  - `422` → validation error (check `message_text` non-blank and `<= 2000` chars).
  - `429 {"error": "rate_limited"}` → toast `"Too many draft requests — please wait a moment"`.
  - `503 {"error": "assistant_unavailable" | "draft_unavailable"}` → toast `"Draft reply is temporarily unavailable"`; DM sending continues unaffected.

---

## 3. Exact `cams-h5` File Map

1. **`src/app/core/constants/api.constants.ts`**
   - Add `ASSISTANT_LED_GROUPS: '/messaging/assistant/led-groups'` and `ASSISTANT_DRAFT_REPLY: '/messaging/assistant/draft-reply'` to `MESSAGING_ENDPOINTS`.
2. **`src/modules/chat/models/chat.models.ts`**
   - Add wire DTOs: `LedGroupItemResponse`, `LedGroupsResponse`, `DraftRecentMessageRequest`, `DraftReplyRequest`, `DraftReplySourceResponse`, `DraftReplyResponse`.
3. **`src/modules/chat/api/chat.api.ts`**
   - Add `listLedGroups()` (`GET`) and `draftReply(payload)` (`POST`, `timeout: 30000`).
4. **`src/modules/chat/models/chat.types.ts`**
   - Extend `DraftReply` with optional fields while keeping `text` and `sourceLabel` backward-compatible with mock mode:
     ```ts
     export type DraftReplyOutcome =
       | 'answer'
       | 'undecided'
       | 'confirming'
       | 'public-only'
       | 'ambiguous'
       | 'unanswered'
       | 'decline';

     export interface DraftReplySaveTarget {
       groupId: string;
       conversationId: string;
       name: string;
       orgId: number;
       orgName: string;
       activityIds: number[];
     }

     export interface DraftReply {
       outcome?: DraftReplyOutcome;
       text: string;
       note?: string | null;
       sourceLabel: string;
       topic?: string;
       activityId?: number | null;
       canSaveToKnowledge?: boolean;
       saveTargets?: DraftReplySaveTarget[];
     }
     ```
5. **`src/modules/chat/data/api/chat.repository.api.ts`**
   - Implement `listLedGroups()` calling `GET /messaging/assistant/led-groups` (degrading cleanly to `[]` on `503`).
   - Implement `draftReply(conversationId, messageId)`:
     - Look up the target message and up to 10 preceding non-recalled messages from the room's local cache in `ApiChatRepository`.
     - Map `senderId === viewer.id ? 'leader' : 'student'` for `recent_messages`.
     - Call `POST /messaging/assistant/draft-reply` and map `DraftReplyResponse` → `DraftReply` (`text: res.draft_text ?? ''`, `sourceLabel: res.source_label`, `outcome: res.outcome`, `note: res.note`, `topic: res.topic`, `activityId: res.activity_id`, `canSaveToKnowledge: res.can_save_to_knowledge`, `saveTargets`).
6. **`src/modules/chat/pages/room.vue`**
   - Lift `isMock` gates on `canDraftReply` and `postSendPrompt` so DM rooms show **Draft reply** whenever `conversation.kind === 'direct' && ledGroups.length > 0`.
   - Disable the Draft reply button while a draft request is in flight (`draftLoading`), insert `draft.text` into the composer when non-empty, display `draft.note` for `confirming` / `ambiguous` / `unanswered` / `decline`, and wire the optional post-send save prompt to `repo.addKnowledge(targetConversationId, { topic, statement, status: 'answer', activityId })`.

---

## 4. Verification Checklist (`cams-h5`)

Run on a clean tree:
```bash
npm run type-check
npm test
npm run test:push
npm run build:h5
```
Include unit tests in `src/modules/chat/tests/api.repository.test.mjs` for:
1. `listLedGroups()` mapping & `503` graceful fallback to `[]`.
2. `draftReply()` request shaping (`recent_messages` role mapping, recalled-message filtering, `<= 10` cap, zero `org_id`/`group_id` sent), `answer` / `confirming` / `unanswered` / `decline` mapping, and `403` / `429` / `503` error propagation.
3. Optional post-send save calling `POST /messaging/groups/{cid}/assistant/knowledge` with `source_kind` omitted (manual) and edited text.
