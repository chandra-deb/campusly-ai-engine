# AI Engine HTTP API & Messaging Metadata Contract

**Status:** Frozen for V1 (M1–M4b), **V2-M0** (`Core -> AI` group lifecycle, Leader Panel APIs, M4a DM `POST /v1/draft-reply` & activity conflict re-checks, **V2 Personal Assistant DM & Proposal APIs**, `/readyz`, `/metrics`, and `AI -> Messaging` metadata `v: 1` & `v: 2`), and **V3-M0** (§5.7 Scoped Personal Assistant & Role Widening).

Companion contracts: [Core AI-Tools V1 (`AI -> Core`)](core-ai-tools.md) · [Core AI-Tools & Personal Assistant V2](core-ai-tools-v2.md) · [Core Org Members & Dynamic Powers V3](core-org-powers-v3.md).

---

## 1. Core → AI Authentication (`campusly-ai-v1`)

All `/v1/*` routes on the AI Engine FastAPI server (`src/campusly_ai/api/`) require an `Authorization: Bearer <jwt>` header verified locally by `verify_core_token` ([core_tokens.py:55-117](../../src/campusly_ai/auth/core_tokens.py#L55-L117)):

| Requirement | Rule |
| --- | --- |
| Header `alg` | Must be exact `"EdDSA"` (HS256 and all other algorithms rejected). |
| Header `kid` | Must match a `<kid>.pem` Ed25519 public key loaded from `CAMPUSLY_AI_CORE_JWT_PUBLIC_KEYS_DIR`. |
| `iss` | Must match `CAMPUSLY_AI_CORE_JWT_ISSUER` (default `campusly-core`). |
| `aud` | Must match `"campusly-ai-v1"`. |
| `iat`, `exp` | Required integer Unix timestamps; `exp > iat`, `exp - iat <= 600`, `±5s` clock-skew leeway. |
| `scope` | Optional space-separated string; checked for exact required scope token per route. |
| `actor_id` | Optional string identifying the initiating Core actor (used for audit columns and default `author_sub` on manual knowledge edits/creates). |

Standard error responses use `{"error": "<code>"}`:
- `401 {"error": "unauthorized"}` — missing, malformed, expired, wrong-issuer, wrong-audience, wrong-alg, or unknown-`kid` JWT.
- `403 {"error": "forbidden"}` — valid JWT lacking the route's required scope.
- `404 {"error": "group_not_found"}` — target `{group_id}` is not registered in `groups`.
- `422` — Pydantic schema validation error (all request models enforce `extra="forbid"`), or `422 {"error": "author_required"}` when `POST .../knowledge` supplies neither `author_sub` nor JWT `actor_id`.

### Scope Matrix

| Route | Method | Required Scope |
| --- | --- | --- |
| `/v1/groups/{group_id}` | `PUT` | `groups:write` |
| `/v1/groups/{group_id}` | `DELETE` | `groups:write` |
| `/v1/groups/{group_id}/settings` | `GET` | `groups:read` |
| `/v1/groups/{group_id}/settings` | `PATCH` | `groups:write` |
| `/v1/groups/{group_id}/knowledge` | `GET` | `knowledge:read` |
| `/v1/groups/{group_id}/knowledge` | `POST` | `knowledge:write` |
| `/v1/groups/{group_id}/knowledge/{item_id}` | `PATCH` | `knowledge:write` |
| `/v1/groups/{group_id}/knowledge/{item_id}` | `DELETE` | `knowledge:write` |
| `/v1/groups/{group_id}/escalations` | `GET` | `escalations:read` |
| `/v1/groups/{group_id}/escalations/{escalation_id}/dismiss` | `POST` | `escalations:write` |
| `/v1/groups/{group_id}/conflicts/{conflict_id}/resolve` | `POST` | `escalations:write` |
| `/v1/draft-reply` | `POST` | `drafts:write` (non-empty `actor_id` required) |
| `/v1/activities/{activity_id}/recheck-conflicts` | `POST` | `activities:recheck` |
| `/v1/personal-dms/{user_id}` | `PUT` | `personal_dms:write` |
| `/v1/personal-dms/{user_id}` | `DELETE` | `personal_dms:write` |
| `/v1/proposals/{proposal_id}` | `GET` | `proposals:read` (non-empty `actor_id` required) |
| `/v1/proposals/{proposal_id}/begin-decision` | `POST` | `proposals:write` (non-empty `actor_id` required) |
| `/v1/proposals/{proposal_id}/finalize-decision` | `POST` | `proposals:write` (non-empty `actor_id` required) |

---

## 2. Implemented Endpoints (M1–M2)

### `GET /healthz`
- **Auth:** none.
- **Response `200`:** `{"status": "ok"}`.

### `PUT /v1/groups/{group_id}`
- **Scope:** `groups:write`.
- **Body (`RegisterGroupInput`, `extra="forbid"`):**
```json
{
  "org_id": "org-cess",
  "conversation_id": "3f0e6d8c-8e1f-45ca-8886-f7dd1918419f",
  "agent_sub": "org-cess-assistant",
  "agent_joined_seq": 0,
  "mode": "auto"
}
```
- **Field constraints:**
  - `org_id`: string, `1..128` chars.
  - `conversation_id`: UUID (unique across all registered groups).
  - `agent_sub`: matches `^[A-Za-z0-9._-]{1,128}$`.
  - `agent_joined_seq`: integer `>= 0` (default `0`; initializes both `agent_joined_seq` and `cursor_seq`).
  - `mode`: `"auto" | "mention_only" | "off"` (default `"auto"`).
- **Responses:**
  - `204 No Content` — created, or idempotent replay matching existing `(org_id, conversation_id, agent_sub)`.
  - `409 {"error": "group_conflict"}` — `group_id` exists with different `(org_id, conversation_id, agent_sub)`, or `conversation_id` is already bound to a different `group_id`.

### `DELETE /v1/groups/{group_id}`
- **Scope:** `groups:write`.
- **Body:** empty.
- **Response:** `204 No Content` (idempotent; deletes the `groups` row and cascades `runs`, `knowledge_items`, and `escalations`).

### `GET /v1/groups/{group_id}/settings`
- **Scope:** `groups:read`.
- **Response `200` (`GroupSettingsOut`):**
```json
{
  "group_id": "grp-code-sprint",
  "mode": "auto",
  "paused_until": "2026-12-22T13:00:00Z",
  "is_paused": true
}
```
- **Errors:** `404 {"error": "group_not_found"}`.

### `PATCH /v1/groups/{group_id}/settings`
- **Scope:** `groups:write`.
- **Body (`UpdateGroupSettingsInput`, `extra="forbid"`):**
  - `mode`: optional `"auto" | "mention_only" | "off"` (cannot be `null` when provided).
  - `paused_until`: optional timezone-aware ISO-8601 datetime (normalized to UTC) or `null` to clear an active pause.
  - At least one of `mode` or `paused_until` must be provided.
- **Response `200`:** updated `GroupSettingsOut`.
- **Errors:** `404 {"error": "group_not_found"}`, `422` on invalid/empty body or naive timestamp.

### `GET /v1/groups/{group_id}/knowledge`
- **Scope:** `knowledge:read`.
- **Query parameters:**
  - `source_message_id` (optional UUID): filters active local items sourced from one chat message (supports inline **`Remembered · Undo`** lookup).
  - `activity_id` (optional int `>= 1`): filters by covered activity.
  - `status` (optional `"answer" | "pending"`).
  - `limit` (int `1..200`, default `100`).
  - `cursor` (optional int `>= 1`): keyset pagination (`id > cursor`), deterministically ordered by `id ASC`.
- **Response `200` (`KnowledgeListOut`):** returns **active local items only** (`group_id == {group_id}`, `superseded_by IS NULL`, `removed_at IS NULL`; never returns sibling-group or other-org items):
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
- **Errors:** `404 {"error": "group_not_found"}`.

### `POST /v1/groups/{group_id}/knowledge`
- **Scope:** `knowledge:write`.
- **Body (`CreateKnowledgeInput`, `extra="forbid"`):**
  - `topic`: non-blank string (`1..120` chars after trim).
  - `statement`: non-blank string (`1..1000` chars after trim).
  - `status`: `"answer" | "pending"` (default `"answer"`).
  - `activity_id`: optional int `>= 1` (`null` for group-wide knowledge).
  - `author_sub`: optional non-blank string (`<= 128`); defaults to JWT `actor_id`.
- **Response `201 Created`:** created manual `KnowledgeItemOut` (`source_kind: "manual"`, `source_message_id: null`, `source_seq: null`).
- **Errors:** `404 {"error": "group_not_found"}`, `422 {"error": "author_required"}` if both `author_sub` and JWT `actor_id` are absent.

### `PATCH /v1/groups/{group_id}/knowledge/{item_id}`
- **Scope:** `knowledge:write`.
- **Body (`UpdateKnowledgeInput`, `extra="forbid"`):**
  - At least one of `topic`, `statement`, `status`, or `activity_id` (`null` allowed to clear activity link) must be provided; optional `author_sub` defaults to JWT `actor_id` or the superseded item's `author_sub`.
- **Behavior:** Atomically supersedes the active local item with a new `source_kind: "manual"` replacement item (`old.superseded_by = new.id`) and closes any open org-wide conflicts referencing `old.id` (`closed_reason: "resolved"`).
- **Response `200` (`UpdateKnowledgeOut`):**
```json
{
  "item": { "...new KnowledgeItemOut..." },
  "superseded_item_id": 42,
  "closed_conflict_ids": [7]
}
```
- **Errors:** `404 {"error": "group_not_found"}`, `404 {"error": "knowledge_not_found"}` (also returned for foreign-group items to avoid existence leaks), `409 {"error": "knowledge_inactive"}` (already superseded or removed).

### `DELETE /v1/groups/{group_id}/knowledge/{item_id}`
- **Scope:** `knowledge:write`.
- **Behavior:** Soft-removes an active local knowledge item (`removed_at`, `removed_by`) and reconciles any open org-wide conflicts referencing it (closing conflicts with `closed_reason: "item_removed"` once `< 2` active conflicting items remain for leader-vs-leader conflicts or `0` remain for leader-vs-Core conflicts).
- **Responses:**
  - `204 No Content` — removed, or idempotent replay on an already-removed local item.
  - `404 {"error": "group_not_found"}` or `404 {"error": "knowledge_not_found"}` (missing or belongs to another group).
  - `409 {"error": "knowledge_inactive"}` — item was already superseded by a newer item.

### `GET /v1/groups/{group_id}/escalations`
- **Scope:** `escalations:read`.
- **Query parameters:**
  - `status`: `"open" | "closed" | "all"` (default `"open"`).
  - `limit`: int `1..200` (default `100`, applied per list so questions and conflicts do not starve each other).
- **Response `200` (`EscalationListOut`):** separates `questions` and `conflicts` cleanly, ordered by `id ASC`. Conflict entries include `conflict_type` (`"leader_vs_leader" | "leader_vs_core"`) and hydrated same-org `items` with `is_local` and `is_active`. **Cross-group isolation:** any item with `is_local == false` redacts `source_message_id` and `source_seq` to `null`; foreign-org items are never hydrated.
- **Errors:** `404 {"error": "group_not_found"}`.

### `POST /v1/groups/{group_id}/escalations/{escalation_id}/dismiss`
- **Scope:** `escalations:write`.
- **Body:** empty.
- **Response `200` (`DismissEscalationOut`):** closes the open local escalation with `closed_reason: "dismissed"`, `closed_by`, and `closed_at` (idempotent `200` if already dismissed).
- **Errors:** `404 {"error": "group_not_found"}`, `404 {"error": "escalation_not_found"}`, `409 {"error": "escalation_already_closed"}` (already closed for a different reason such as `resolved` or `leader_replied`).

### `POST /v1/groups/{group_id}/conflicts/{conflict_id}/resolve`
- **Scope:** `escalations:write`.
- **Body (`ResolveConflictInput`, discriminated by `action`, `extra="forbid"`):**
  - Leader-vs-leader: `{"action": "choose_item", "winning_item_id": 42}`
  - Leader-vs-Core: `{"action": "confirm_core"}`
- **Behavior (strictly DB-only — never auto-posts to Messaging):**
  - Acquires locks in canonical order (`groups` `FOR KEY SHARE` -> `knowledge_items` ascending `id` -> `escalations` ascending `id`).
  - **Strict cross-group ownership:** never mutates another group's `knowledge_items`.
    - For `choose_item` with a local winner: same-group losers get `superseded_by = winner.id`; sibling-group items remain untouched (`unchanged_foreign_item_ids`) and only this local conflict closes.
    - For `choose_item` with a sibling-group winner: local losers are soft-removed (`removed_at`, `removed_by`, leaving `superseded_by = NULL` so deleting the sibling group cannot resurrect them).
    - For `confirm_core`: any local active referenced items are soft-removed; foreign items remain untouched.
  - Secondary open org conflicts referencing newly inactivated local items are reconciled (`item_removed`) within the same transaction.
- **Response `200` (`ResolveConflictOut`):**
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
    "winning_item_id": 42,
    "superseded_item_ids": [41],
    "removed_item_ids": [],
    "unchanged_foreign_item_ids": []
  },
  "clarification_suggestion": "Quick update on venue: Main Auditorium A101",
  "closed_related_conflict_ids": []
}
```
- **Errors:**
  - `404 {"error": "group_not_found"}` or `404 {"error": "conflict_not_found"}` (missing, foreign group, or `kind != "conflict"`).
  - `409 {"error": "conflict_already_closed"}`
  - `409 {"error": "core_conflict_requires_confirm_core"}`
  - `409 {"error": "not_a_core_conflict"}`
  - `409 {"error": "invalid_winning_item"}`
  - `409 {"error": "winning_item_inactive"}`

---

## 3. Outbound Messaging Reply Contract (`AI -> Messaging` & `cams-h5`)

Every non-silent student question reply posted via `POST /v1/conversations/{conversation_id}/messages` ([question_run.py:299-310](../../src/campusly_ai/agents/question_run.py#L299-L310)) carries:
- `client_key`: deterministic `"q-<first_message_id>"` for safe idempotent retry (`200` on replay, `409 key_conflict` logged without retrying).
- `text`: plain-text fallback (`1..600` chars after truncation).
- `reply_to_seq`: integer sequence number of the last coalesced student message (`last_msg.seq`, never a UUID).
- `metadata`: structured JSON object (`v: 1`) validated client-side by `validate_metadata()` ([models.py:61-125](../../src/campusly_ai/messaging/models.py#L61-L125)) before sending.

### Metadata v1 Schema (`cams-h5` aligned)

```json
{
  "v": 1,
  "outcome": "answer",
  "headline": "Answer",
  "body": "Yes — bring a laptop with Python 3.12+ installed.",
  "sources": [
    {"label": "From the activity page", "activityId": 101},
    {"label": "Chandra · 13 Dec", "messageId": "550e8400-e29b-41d4-a716-446655440000"},
    {"label": "Chandra · 13 Dec · Code Sprint 2026"}
  ],
  "suggestions": [
    {"label": "Code Sprint 2026", "message": "Where is Code Sprint 2026 held?"}
  ],
  "topic": "laptop requirement",
  "activityId": 101
}
```

| Field | Type / Constraint | Notes |
| --- | --- | --- |
| `v` | integer `1` | Schema version discriminator. |
| `outcome` | enum string | One of `answer`, `undecided`, `passed-on`, `already-escalated`, `confirming`, `public-only`, `choose-activity`, `personal-status`, `decline`. (`silent` never sends a message.) |
| `headline` | string | Fixed display badge (`Answer`, `Not decided`, `Passed on`, `With organizers`, `Confirming`, `Public details`, `Which activity?`, `Your status`, `Private`). |
| `body` | string | Grounded display body matching plain `text`. |
| `sources` | array (`<= 6` items) | Each item has `label` (`<= 80` chars) and optional `activityId` (int) or `messageId` (UUID string, **included only for chat-sourced knowledge in the current group**; omitted for manual Leader Panel items and cross-group same-org knowledge). |
| `suggestions` | array (`<= 4` items) | Quick-reply chips `{label (<= 60), message (<= 200)}`. |
| `topic` | optional string (`<= 80`) | Included when non-empty. |
| `activityId` | optional integer | Included when a single activity is targeted. |

### Messaging Schema v6 Metadata Wire Bounds (Enforced Client-Side & Server-Side)

- Top-level JSON object only (`dict`), canonical UTF-8 byte length `<= 4096`
- Maximum nesting depth `<= 6`, total object keys `<= 64`, key length `1..64`, array length `<= 64`, total JSON nodes `<= 128`
- Strict safe integers only (`|n| <= 2^53 - 1`); **no floats**; no NUL bytes or lone UTF-16 surrogates.

---

## 4. Implemented Endpoints (M4a — Backend-Only)

### `GET /readyz` & `GET /metrics`
- **`GET /readyz`** (no auth): executes `SELECT 1` against PostgreSQL; returns `200 {"status": "ready"}` or `503 {"status": "not_ready"}`.
- **`GET /metrics`** (no auth): Prometheus text (`text/plain; version=0.0.4`) exposing low-cardinality monotonic counters (`campusly_ai_runs_completed_total`, `campusly_ai_runs_failed_total`, `campusly_ai_draft_replies_total`, `campusly_ai_activity_rechecks_enqueued_total`, `campusly_ai_f8_cursor_expired_total`, `campusly_ai_retention_processed_events_deleted_total`, `campusly_ai_retention_terminal_runs_deleted_total`) with zero user, group, or conversation labels.

### `POST /v1/draft-reply`
- **Scope:** `drafts:write` **and** mandatory non-empty JWT `actor_id` (`401 {"error": "unauthorized"}` if omitted or blank).
- **Headers:** all responses (`200` and errors) carry `Cache-Control: no-store`.
- **Privacy & Trust Invariants:**
  - Synchronous bounded call (`draft_reply_timeout_seconds <= 22s`, strictly below Core's `25s` read timeout).
  - Never calls Messaging (never joins, reads, or posts in DMs), never creates `runs` rows, never persists or logs DM text, and never holds a DB transaction open across Core/LLM I/O.
  - Verifies every claimed `led_groups` entry against local `groups` (rejecting any org mismatch with `409 {"error": "org_mismatch"}`, any unsynced group with `409 {"error": "group_not_synced"}`, and failing closed with `503 {"error": "draft_unavailable"}` whenever any claimed led group or same-org group has `needs_resync=True`, re-checked inside every knowledge-read session so stale/recalled knowledge cannot be served mid-F8 recovery).
  - Loads local active knowledge for `led_groups` plus verified same-org sibling activity knowledge (`activity_id IS NOT NULL` only; sibling group-wide `activity_id IS NULL` items are never loaded).
  - Strips `source_message_id` and `author_sub` everywhere; strips sibling author/group identifiers from both prompt context (`group_id=""`) and returned sources (`"Organizer note · <Activity>"`, `group_id: null`), and strips non-led sibling `conflict_details`.
- **Body (`DraftReplyInput`, `extra="forbid"`):**
```json
{
  "message_text": "Can we submit in Java for Code Sprint?",
  "recent_messages": [
    {"sender_role": "student", "text": "Hi! Quick question about Code Sprint"}
  ],
  "led_groups": [
    {
      "group_id": "550e8400-e29b-41d4-a716-446655440000",
      "org_id": "org-12",
      "name": "Code Sprint 2026",
      "activity_ids": [101]
    }
  ],
  "activity_id": 101
}
```
  - Bounds: `message_text` `1..2000` trimmed chars, `recent_messages` `0..10` turns (`1..1000` trimmed chars each), `led_groups` `1..50` unique `group_id`s (`activity_ids` `0..20` positive ints each), optional `activity_id >= 1` (resolved strictly via Core public view — no draft oracle).
- **Response `200 OK` (`DraftReplyOut`):**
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
  "can_save_to_knowledge": false
}
```
  - `outcome`: `"answer" | "undecided" | "confirming" | "public-only" | "ambiguous" | "unanswered" | "decline"`.
  - `can_save_to_knowledge`: `true` when `outcome` is `"unanswered"`, `"ambiguous"`, or `"undecided"`; `false` otherwise.
- **Errors:** `401 {"error": "unauthorized"}`, `403 {"error": "forbidden"}`, `409 {"error": "org_mismatch" | "group_not_synced"}`, `422`, `429 {"error": "rate_limited"}`, `503 {"error": "assistant_busy" | "draft_unavailable"}` (`draft_unavailable` includes fail-closed rejection while any participating or same-org group has `needs_resync=True`).

### `POST /v1/activities/{activity_id}/recheck-conflicts`
- **Scope:** `activities:recheck`.
- **Body (`RecheckActivityInput`, `extra="forbid"`):**
```json
{
  "org_id": "org-12",
  "group_ids": ["550e8400-e29b-41d4-a716-446655440000"],
  "reason": "session_updated",
  "activity_version": "pub-a1b2c3d4e5f60718"
}
```
- **Behavior:** Discovers the union of registered non-`off` groups in `org_id` matching `group_ids` plus any registered non-`off` group in `org_id` holding active `knowledge_items` or open `conflict` `escalations` for `activity_id`. Enqueues/coalesces one `kind="activity_recheck"` run per target group via partial unique index `uq_runs_pending_activity_recheck` (`not_before = now + recheck_coalesce_seconds`) and returns immediately without calling the LLM on Core's HTTP path. While a target group has `needs_resync=True`, `claim_next` holds the queued run pending and `run_activity_recheck` fails closed (`GroupResyncInProgressError`, deferred by the worker without burning attempts or mutating escalations) until F8 history/redaction catch-up clears `needs_resync=False`.
- **Response `202 Accepted` (`RecheckActivityOut`):**
```json
{
  "activity_id": 101,
  "enqueued_group_ids": ["550e8400-e29b-41d4-a716-446655440000"]
}
```

---

## 5. V2 Personal Assistant DM, Proposals & Metadata v2 (Frozen for V2-M0)

All V2 endpoints below live on the AI Engine FastAPI server under `Core -> AI` Ed25519 auth (`aud: campusly-ai-v1`), enforce `extra="forbid"`, and return `Cache-Control: no-store`.

### 5.1 `PUT /v1/personal-dms/{user_id}`
- **Scope:** `personal_dms:write`.
- **Body (`RegisterPersonalDmInput`, `extra="forbid"`):**
```json
{
  "conversation_id": "550e8400-e29b-41d4-a716-446655440010",
  "agent_sub": "pa-u-pres-1",
  "agent_joined_seq": 0
}
```
  - `agent_sub` MUST equal `f"pa-{user_id}"` and match `^pa-[A-Za-z0-9._-]{1,124}$`.
  - `conversation_id`: unique UUID across both `groups` and `personal_dms`.
- **Responses:**
  - `204 No Content` — registered, or idempotent replay matching existing `(user_id, conversation_id, agent_sub)`.
  - `409 {"error": "personal_dm_conflict"}` — mismatched `conversation_id` or `agent_sub`, or `conversation_id` already bound to another DM/group.

### 5.2 `DELETE /v1/personal-dms/{user_id}`
- **Scope:** `personal_dms:write`.
- **Response:** `204 No Content` (idempotent; removes the DM registration and cancels pending personal-DM runs/open proposals).

### 5.3 `GET /v1/proposals/{proposal_id}`
- **Scope:** `proposals:read` **and** non-empty JWT `actor_id` (`401 {"error": "unauthorized"}` if omitted).
- **Behavior:** Loads the proposal and its latest revision (or optional `?revision=<n>` query param to inspect a specific revision). Verifies `proposal.owner_user_id == claims.actor_id` (returns `404 {"error": "proposal_not_found"}` for foreign users to avoid existence leaks). Evaluates TTL expiry lazily (`pending_approval` with `expires_at <= now` transitions to `expired`).
- **Response `200`:** `ProposalDetailOut` matching Section 6.2 of [Core AI-Tools & Personal Assistant V2](core-ai-tools-v2.md) (with `org_name` omitted or hydrated by Core, and `hydrated_entities` serialized directly from `ProposalRevision.hydrated_entities`).

### 5.4 `POST /v1/proposals/{proposal_id}/begin-decision`
- **Scope:** `proposals:write` **and** non-empty JWT `actor_id`.
- **Purpose:** Atomically validates and locks `(proposal_id, revision)` before Core executes business mutations (or immediately marks `cancelled` if `decision == "cancel"`).
- **Body (`BeginDecisionInput`, `extra="forbid"`):**
```json
{
  "revision": 2,
  "decision": "approve",
  "variant": "publish"
}
```
- **Behavior (single short DB transaction with `SELECT ... FOR UPDATE` on `proposals`):**
  - Verifies `owner_user_id == actor_id` (`404` otherwise).
  - If `revision < current_revision` → `409 {"error": "proposal_superseded"}`.
  - If `status == "expired"` or `expires_at <= now` → marks `expired`, returns `409 {"error": "proposal_expired"}`.
  - If `status == "executing"` → `409 {"error": "proposal_executing"}`.
  - If `status IN ("executed", "cancelled", "failed")` → `409 {"error": "proposal_already_decided"}`.
  - If `decision == "approve"` and `variant not in allowed_variants` → `409 {"error": "invalid_variant"}`.
  - If `decision == "cancel"`: transitions status to `"cancelled"`, records `decided_at`, returns `200`.
  - If `decision == "approve"`: transitions status to `"executing"` (blocking concurrent DM runs from superseding this revision), records `locked_variant = variant`, returns `200` with canonical frozen payload:
```json
{
  "proposal_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "owner_user_id": "u-pres-1",
  "conversation_id": "550e8400-e29b-41d4-a716-446655440010",
  "org_id": 12,
  "revision": 2,
  "status": "executing",
  "decision": "approve",
  "variant": "publish",
  "content_hash": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "actions": [ ...canonical action objects... ],
  "expected_versions": {"101": "act-9f1a2b3c4d5e6f70"}
}
```

### 5.5 `POST /v1/proposals/{proposal_id}/finalize-decision`
- **Scope:** `proposals:write` **and** non-empty JWT `actor_id`.
- **Purpose:** Idempotently commits Core's authoritative receipt & execution outcome to AI Engine, and enqueues a short confirmation follow-up message in the organizer's Personal DM (unless `revert_to_pending` is set on a pre-commit Core transient error).
- **Body (`FinalizeDecisionInput`, `extra="forbid"`):**
```json
{
  "revision": 2,
  "decision": "approve",
  "variant": "publish",
  "receipt_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "content_hash": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "execution_status": "succeeded",
  "execution_result": {
    "summary": "Created and published Python Workshop (1 session).",
    "activity_id": 105,
    "activity_status": "PUBLISHED",
    "created_session_ids": [601],
    "created_window_ids": [],
    "assigned_volunteer_student_ids": [],
    "group_conversation_id": "550e8400-e29b-41d4-a716-446655440099"
  },
  "error": null,
  "revert_to_pending": false
}
```
  - `execution_status`: `"succeeded" | "failed" | "cancelled"`.
  - When `revert_to_pending == true` (only valid if `execution_status == "failed"` and no Core receipt committed, e.g., transient DB lock timeout), transitions `executing` → `pending_approval` without posting a failure message so the organizer can tap Approve again.
  - Otherwise transitions `executing` (or `pending_approval` during Core crash reconciliation) → `"executed"` / `"failed"` / `"cancelled"` idempotently (replays with matching `receipt_id` return `200`).
- **Response `200`:** updated `ProposalDetailOut` (including `hydrated_entities` from `ProposalRevision.hydrated_entities`).

---

### 5.6 Outbound Personal DM Metadata v2 (`AI -> Messaging` & `cams-h5`)

Group assistant messages continue using `v: 1` (Section 3, unchanged). Personal Assistant DM messages use **`v: 2`**, strictly obeying Messaging Schema v6's 4,096-byte / depth-6 / 64-key / 128-node / no-float bounds:

#### A. Proposal Card Pointer (`kind: "proposal"`)
```json
{
  "v": 2,
  "kind": "proposal",
  "headline": "Review proposal",
  "body": "Ready to create Python Workshop (Fri 26 Dec, 14:00–17:00, B201, 60 seats).",
  "proposalId": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "revision": 2,
  "proposalKind": "create_activity_bundle",
  "summary": "1 session · Fri 26 Dec, 14:00–17:00 · B201 · 60 seats + waitlist",
  "suggestions": [
    {"label": "Change capacity", "message": "Change max participants to 80"},
    {"label": "Add a second session", "message": "Add a second session on Saturday 10:00–12:00"}
  ]
}
```
- `cams-h5` hydrates live action details, diff, and actionable buttons (`Create & Publish` / `Save as Draft` / `Approve` / `Cancel`) via `GET /api/messaging/assistant/proposals/{proposalId}`.

#### B. Read-Only Attendance / Activity Report (`kind: "report"`)
```json
{
  "v": 2,
  "kind": "report",
  "headline": "Attendance report",
  "body": "Python Workshop (Today · Session 1): 44/60 checked in (73%). Window 1 is active until 14:30.",
  "reportType": "attendance",
  "metrics": [
    {"label": "Registered", "value": "60"},
    {"label": "Checked in", "value": "44 (73%)"},
    {"label": "Active window", "value": "Window 1 · Volunteer QR"},
    {"label": "Volunteers on shift", "value": "2 / 3"}
  ],
  "activityId": 101,
  "suggestions": [
    {"label": "Extend window 15m", "message": "Extend Window 1 for Python Workshop by 15 minutes"},
    {"label": "Who hasn't checked in?", "message": "Show who hasn't checked in for Window 1 of Python Workshop"}
  ]
}
```
- Note: `metrics` values are formatted strings (never JSON floats, obeying Messaging Schema v6's strict no-float metadata rule!), capped at `<= 8` items.

#### C. Conversational Reply / Disambiguation / Execution Receipt (`kind: "reply"`)
```json
{
  "v": 2,
  "kind": "reply",
  "headline": "Which student?",
  "body": "I found 2 students named Rahim. Tap one to assign as volunteer:",
  "activityId": 101,
  "proposalId": null,
  "suggestions": [
    {"label": "Rahim Ahmed · STU-2023-0012 · CST", "message": "Use Rahim Ahmed (STU-2023-0012)"},
    {"label": "Rahim Khan · STU-2022-0104 · AI", "message": "Use Rahim Khan (STU-2022-0104)"}
  ]
}
```
- On execution confirmation replies posted after `finalize-decision`, `headline` is `"Done"`, `proposalId` links the completed proposal, and `activityId` enables an **"Open Activity"** deep-link button in `cams-h5`.

---

### 5.7 V3-M0 Additive Updates: Scoped Personal Assistant & Role Widening

V3 Phase 1 (`V3-M1a` + `V3-M1b`) introduces delegated Org `MEMBER`s with dynamic capability grants (see [Core Org Members & Dynamic Powers Contract](core-org-powers-v3.md)). **Zero breaking changes** are made to Core→AI `/v1/personal-dms/*`, `/v1/proposals/*`, outbound `metadata` v2, or `campusly-ai-engine`'s PostgreSQL schema (`0004_v2_personal_assistant` remains head; `personal_dms` and `proposals` already scope by `user_id` and `org_id`).

Additive/behavioral updates on the engine boundary:
1. **`OrganizerOrgContext` (`AI -> Core` response from `GET /ai-tools/v2/users/{user_id}/context`):**
   - `role` widens from `Literal["PRESIDENT", "ADMIN"]` → `Literal["PRESIDENT", "MEMBER", "ADMIN"]`.
   - Optional `display_title: str | None = None` added (strict `extra="forbid"` updated on both Core and AI Engine — **rollout rule:** deploy AI Engine's `v2_models.py` widening before Core emits `display_title` or `role="MEMBER"` on `/ai-tools/v2/users/{user_id}/context`).
   - `X-Campusly-Actor-Id` is now **mandatory** on `GET /ai-tools/v2/users/{user_id}/context` and must equal `user_id` (AI Engine already sends `actor_id=dm.user_id`).
2. **Deterministic per-power scoping in `campusly-ai-engine` (`V3-M1b`):**
   - `_ScopedPersonalTools` enforces each org's effective `powers[]` deterministically before issuing Core calls:
     - `list_org_activities` / `get_activity_detail` → require `"activity.read_internal"` on target `org_id`.
     - `get_activity_attendance_report` / `get_org_attendance_report` → require `"attendance.read_stats"` on target `org_id`.
     - `search_students` → require at least one of `"volunteer.manage"` or `"registration.review"` across authorized orgs.
     - `validate_proposal` → pre-checks `required_power_for_action(a)` against `org_powers[org_id]` before calling Core, returning a concise refusal naming the missing power while Core remains authoritative on dry-run and execution.
   - `PERSONAL_ASSISTANT_SYSTEM_PROMPT` frames the user as an authorized organizer (`President`, `Acting President`, `Delegated Member`, or `Admin`) and enforces draft-only proposals when `activity.create` is held without `activity.publish`.
3. **Mid-flight revocation (`missing_powers` & `revert_to_pending`):**
   - AI Engine's `GET /v1/proposals/{proposal_id}` response stays unchanged. Core's user-facing `GET /api/messaging/assistant/proposals/{proposal_id}` proxy overlays `missing_powers: list[str]` (and strips `"publish"` + updates `preferred_variant="draft"` on `create_activity_bundle` when `activity.create` remains held) by re-evaluating `PermissionService` against parsed `V2Action` objects. On pre-TX `403 permission_denied` during `decide_proposal`, Core calls `finalize-decision` with `revert_to_pending=True` so the card remains inspectable/cancellable instead of turning terminal `failed`.
   - When a member loses their last operational power (or membership), `personal_assistant.use` becomes `False`; Core returns `403 permission_denied` on `pa-<user_id>` credential minting and `/ai-tools/v2/*` calls, and AI Engine invalidates the cached agent token and stops cleanly (posting an `"Access inactive"` notice only if a previously cached token is still briefly valid).
