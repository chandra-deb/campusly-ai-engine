# AI Engine HTTP API & Messaging Metadata Contract

**Status:** Frozen for V1 (M1–M4b), **V2-M0** (§5), **V3-M0** (§5.7 Scoped Personal Assistant & Role Widening), and **V3-M2-M0** (§5.8 Command Center, Migration `0005`, Escalation Answer & Member-Request Handoffs).

Companion contracts: [Core AI-Tools V1 (`AI -> Core`)](core-ai-tools.md) · [Core AI-Tools & Personal Assistant V2](core-ai-tools-v2.md) · [Core Org Members & Dynamic Powers V3](core-org-powers-v3.md) · [Core Command Center V3-M2](core-command-center-v3-m2.md).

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
  "body": "I found 2 students matching Krishna. Tap one to assign as volunteer:",
  "activityId": 101,
  "proposalId": null,
  "suggestions": [
    {"label": "Krishna Roy · STU-2023-0012 · CST", "message": "Use Krishna Roy (STU-2023-0012)"},
    {"label": "Krishna Murthi · STU-2022-0104 · AI", "message": "Use Krishna Murthi (STU-2022-0104)"}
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

---

### 5.8 V3-M2-M0 Updates: Command Center, Migration `0005`, Escalation Answer & Member-Request Handoffs

Extends §5 for [V3-M2 Command Center](core-command-center-v3-m2.md) with one append-only PostgreSQL migration (`0005_v3_m2_command_center` off `0004_v2_personal_assistant`), idempotent knowledge/conflict mutation keys, **four** new `Core -> AI` HTTP endpoints (`POST .../escalations/{id}/answer`, `GET .../escalations/{id}`, `POST /v1/proposals/member-request`, `GET /v1/proposals/member-requests/open-count`), complete `'personal_dm_inbound_card'` queue/worker semantics, dual-DM notification routing, and lockstep `extra="forbid"` DTO widening (all enforcing `Cache-Control: no-store`).

#### A. Append-Only Migration `0005_v3_m2_command_center`
- **`proposals` columns:**
  - `origin TEXT NOT NULL DEFAULT 'self'` (`CHECK (origin IN ('self', 'member_request'))`)
  - `requested_by_user_id TEXT NULL`
  - `requested_by_name TEXT NULL`
  - `request_reason TEXT NULL`
  - `source_proposal_id TEXT NULL` (canonical idempotency key `f"{member_proposal_id}:{revision}"` for handoff deduplication)
- **Indexes on `proposals`:**
  - Drop old `uq_proposals_active_owner` and recreate narrowed to `origin = 'self'`:
    `CREATE UNIQUE INDEX uq_proposals_active_owner ON proposals (owner_user_id) WHERE origin = 'self' AND status IN ('pending_approval', 'executing')`
  - `CREATE UNIQUE INDEX uq_proposals_source_proposal_id ON proposals (source_proposal_id) WHERE source_proposal_id IS NOT NULL`
  - `CREATE INDEX idx_proposals_member_request_open ON proposals (requested_by_user_id, org_id) WHERE origin = 'member_request' AND status IN ('pending_approval', 'executing')`
- **`knowledge_items` idempotency column & index:**
  - `client_key TEXT NULL` (`CHECK (client_key IS NULL OR client_key ~ '^[A-Za-z0-9._-]{1,128}$')`)
  - `CREATE UNIQUE INDEX uq_knowledge_items_group_client_key ON knowledge_items (group_id, client_key) WHERE client_key IS NOT NULL`
  - `POST /v1/groups/{group_id}/knowledge` accepts optional `client_key` (`^[A-Za-z0-9._-]{1,128}$`) on `CreateKnowledgeInput`: fresh insert returns `201 Created`; conflict on `(group_id, client_key)` returns `200 OK` with the existing `KnowledgeItemOut` (genuinely idempotent across retries!).
  - `PATCH /v1/groups/{group_id}/knowledge/{item_id}` accepts optional `client_key` (`^[A-Za-z0-9._-]{1,128}$`) on `UpdateKnowledgeInput` and persists it on the new replacement `KnowledgeItem` row: on crash retry after the original `item_id` was already superseded (`superseded_by IS NOT NULL`), if the replacement item has matching `client_key`, return `200 OK` with `UpdateKnowledgeOut(item=_to_item_out(replacement), superseded_item_id=item_id, closed_conflict_ids=[])` instead of `409 knowledge_inactive`!
  - `POST /v1/groups/{group_id}/conflicts/{conflict_id}/resolve` accepts optional `idempotency_key` (`^[A-Za-z0-9._-]{1,128}$`) on `ResolveConflictInput`, stored inside `escalation.resolution["idempotency_key"]`: on crash retry, if the conflict is already `closed` with `closed_reason == "resolved"` and `escalation.resolution.get("idempotency_key") == body.idempotency_key`, return `200 OK` with the stored `ResolveConflictOut` instead of `409 conflict_already_closed`!
- **`runs` check constraint:**
  - Extend `ck_runs_kind` to include `'personal_dm_inbound_card'` (`personal_dm_user_id NOT NULL AND group_id IS NULL` in `ck_runs_target_scope`).

#### B. `POST /v1/groups/{group_id}/escalations/{escalation_id}/answer` & `GET /v1/groups/{group_id}/escalations/{escalation_id}`
- **Scope:** `escalations:write` for `POST .../answer` (`Core -> AI` Ed25519 JWT; `claims.actor_id` / `author_sub` resolved same as `POST /knowledge`), `escalations:read` for `GET .../escalations/{escalation_id}` (optional single-item lookup used by Phase B dry-run validation & hydration).
- **Purpose:** Atomically validates and closes an open question escalation as `"answered"`, optionally records a manual knowledge item under strict canonical lock order (`groups` → `knowledge_items` → `escalations`), stores `idempotency_key` inside `escalation.resolution` (`JSONB`), and returns `message_seq` so Core can safely post the human reply with `reply_to_seq` AFTER closure (eliminating orphan group messages on `409`/`422`!).
- **Body (`AnswerEscalationInput`, `extra="forbid"`):**
```json
{
  "idempotency_key": "esc-ans-7c9e6679-7425-40de-944b-e07fc1f90ae7-r1-19",
  "reply_text": "Laptops are required and power strips are provided.",
  "post_reply_to_group": true,
  "save_to_knowledge": true,
  "topic": "Laptops",
  "statement": "Laptops are required and power strips are provided.",
  "activity_id": 101,
  "author_sub": "human:u-mgr-1"
}
```
  - `idempotency_key`: required str matching `^[A-Za-z0-9._-]{1,128}$`.
  - `reply_text`: required trimmed non-blank str (`1..2000` chars).
  - When `save_to_knowledge == true`:
    - `topic` (`1..120`, trimmed non-blank) defaults to `escalation.topic.strip()[:120]` when omitted/`null`.
    - `statement` (`1..1000`, trimmed non-blank) defaults to `reply_text.strip()[:999] + "…"` (if `> 1000`) else `reply_text.strip()` when omitted/`null`.
    - A non-empty `author_sub` or `claims.actor_id` is required (`422 author_required`).
- **Response `200` (`AnswerEscalationOut`):**
```json
{
  "escalation_id": 19,
  "group_id": "11111111-2222-4333-8444-555555555555",
  "message_seq": 42,
  "status": "closed",
  "closed_reason": "answered",
  "closed_at": "2026-12-26T06:00:00Z",
  "closed_by": "u-mgr-1",
  "knowledge_item_id": 55
}
```
  - `knowledge_item_id: int | None` (`null` when `save_to_knowledge == false`).
- **Idempotency & Errors (`POST .../answer`):**
  - If escalation is already closed with `closed_reason == "answered"` AND `resolution.get("idempotency_key") == body.idempotency_key`, return **`200 OK`** with the exact stored `AnswerEscalationOut` (including `message_seq` and `knowledge_item_id`, whether `save_to_knowledge` is `true` or `false`!).
  - Otherwise: `404 group_not_found`, `404 escalation_not_found`, `409 escalation_not_question`, `409 escalation_already_closed`.
- **Single-escalation lookup (`GET /v1/groups/{group_id}/escalations/{escalation_id}`):**
  - **Scope:** `escalations:read`, `Cache-Control: no-store`.
  - **Response `200 OK`:** Discriminated union **`QuestionEscalationOut | ConflictEscalationOut`** (discriminated by `"kind": "question" | "conflict"`, reusing the exact existing schemas in `src/campusly_ai/api/escalations.py:39-94` with sibling `source_message_id` redaction preserved on conflicts).
  - **Errors:** `404 {"error": "group_not_found"}`, `404 {"error": "escalation_not_found"}`.

#### C. `POST /v1/proposals/member-request` & `GET /v1/proposals/member-requests/open-count`
- **Scope:** `proposals:write` **and** non-empty JWT `actor_id` (MUST equal `requested_by_user_id`; `401 unauthorized` if omitted, `403 actor_mismatch` if mismatched).
- **Purpose:** Atomically creates an independent `origin = 'member_request'` proposal owned by `owner_user_id` (the org's Real `PRESIDENT`), computes canonical C7 `content_hashes`, persists revision `1`, and enqueues a `'personal_dm_inbound_card'` run in the **same PostgreSQL transaction**.
- **Body (`CreateMemberRequestProposalInput`, `extra="forbid"`):**
```json
{
  "source_proposal_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7:1",
  "owner_user_id": "u-pres-1",
  "conversation_id": "550e8400-e29b-41d4-a716-446655440010",
  "org_id": 12,
  "org_name": "CESS",
  "requested_by_user_id": "u-member-1",
  "requested_by_name": "Krishna Roy",
  "request_reason": "Draft is ready for Friday's workshop.",
  "kind": "publish_activity",
  "title": "Publish Python Workshop",
  "summary": "Krishna Roy requested to publish Python Workshop (1 session · Fri 14:00 · B201)",
  "actions": [
    {
      "type": "publish_activity",
      "activity_id": 105,
      "expected_version": "act-9f1a2b3c4d5e6f70",
      "create_group": true
    }
  ],
  "allowed_variants": ["execute"],
  "preferred_variant": "execute",
  "expected_versions": {"105": "act-9f1a2b3c4d5e6f70"},
  "hydrated_entities": {
    "activities": [{"id": 105, "title": "Python Workshop", "status": "DRAFT"}],
    "sessions": [],
    "students": [],
    "groups": [],
    "escalations": [],
    "knowledge_items": [],
    "org_members": [],
    "presets": []
  },
  "warnings": []
}
```
- **Invariants, Expiry & Errors (`POST /v1/proposals/member-request`):**
  - **Expiry / TTL:** Sets `expires_at = now + timedelta(hours=settings.proposal_ttl_hours)` (default `24h`, matching `create_or_revise_proposal` at `proposals/store.py:264`). Passive TTL expiry via `retention.py` transitions expired `member_request` rows to `'expired'` without sending a requester DM notification (consistent with V2 self-proposals).
  - **Concurrency-safe anti-spam cap (`<= 5`):** Inside the DB transaction, acquire `pg_advisory_xact_lock(hashtext('mreq:' || org_id || ':' || requested_by_user_id))` BEFORE checking replay and counting open `origin = 'member_request'` rows (`status IN ('pending_approval', 'executing')` and `expires_at > now`, lazily expiring stale rows). If count `>= 5` → `409 {"error": "request_limit_reached"}`.
  - **Idempotency on `source_proposal_id`:** If a proposal with the same `source_proposal_id` already exists: if `(org_id, owner_user_id, requested_by_user_id)` match, return `200 OK` with existing `ProposalDetailOut`; if mismatched, return `409 {"error": "source_proposal_conflict"}`.
  - Never touches or supersedes any `origin = 'self'` proposal for `owner_user_id`.
  - Requires registered `PersonalDm` for `owner_user_id` (`404 personal_dm_not_found` otherwise; Core ensures it via `_ensure_personal_dm_for_user` beforehand).
- **Response `201 Created` (or `200 OK` on replay):** `ProposalDetailOut` (with `origin: "member_request"`, `requested_by_user_id`, `requested_by_name`, `request_reason`).
- **Dry-run anti-spam count endpoint (`GET /v1/proposals/member-requests/open-count`):**
  - **Scope:** `proposals:read`, `Cache-Control: no-store`.
  - **Query params:** `org_id: int` (`>= 1`), `requested_by_user_id: str` (non-blank).
  - **Purpose:** Read-only check called by Core Phase B dry-run validation on `submit_president_request` so members get immediate `request_limit_reached` feedback before seeing a confirm card. Counts `origin == 'member_request' AND status IN ('pending_approval', 'executing') AND expires_at > now` (non-mutating).
  - **Response `200 OK` (`OpenMemberRequestCountOut`, `extra="forbid"`):** `{ "org_id": 12, "requested_by_user_id": "u-member-1", "open_count": 2, "limit": 5 }`.

#### D. `'personal_dm_inbound_card'` Run Queue, Worker Dispatch & Handler Contract
To prevent unknown run kinds from silently misrouting to `"leader_statement"` (`execution/queue.py:492-502`), V3-M2a MUST wire all 5 layers:
1. **`RunKind` (`execution/queue.py`):** Add `"personal_dm_inbound_card"` to `RunKind` and add an explicit `elif run.kind == "personal_dm_inbound_card": kind = "personal_dm_inbound_card"` branch in `claim_next`.
2. **Resync exemption (`execution/queue.py:claim_next`):** Exempt BOTH `"personal_dm_confirmation"` AND `"personal_dm_inbound_card"` from `resyncing_personal_dms` blocking (`Run.kind.in_(("personal_dm_confirmation", "personal_dm_inbound_card"))`).
3. **Enqueue helper (`enqueue_personal_dm_inbound_card`):**
   - `dedupe_key = f"dm_inbound_card:{proposal_id}:{revision}"`
   - `sender = "core"`, `group_id = None`, `personal_dm_user_id = owner_user_id`
   - `payload = {"messages": [], "maybe": False, "proposal_id": str(proposal_id), "revision": revision}`
4. **Worker dispatch (`src/campusly_ai/worker.py:101-112`):** Add `"personal_dm_inbound_card"` to `is_personal_dm = lease.kind in ("personal_dm_turn", "personal_dm_confirmation", "personal_dm_inbound_card")` at `:101` AND dispatch `elif lease.kind == "personal_dm_inbound_card": await run_personal_dm_inbound_card(lease, deps, now=now)`.
5. **Handler (`agents/personal_dm_run.py:run_personal_dm_inbound_card`):**
   - Load `PersonalDm` (`user_id == lease.personal_dm_user_id`) and `(Proposal, ProposalRevision)`. If DM missing, proposal missing, `proposal.status != "pending_approval"`, or `rev.posted_message_id is not None`: return cleanly (idempotent no-op).
   - Build `metadata` v2 via `build_v2_proposal_metadata(..., origin="member_request", requested_by_name=proposal.requested_by_name)` (strictly `<= 4096` UTF-8 bytes with deterministic truncation).
   - Send via `_send_dm_message(deps, dm, client_key=f"mreq-{proposal_id}-r{revision}", text=card_text, metadata=metadata, reply_to_seq=None)` (Schema-v6-compliant `client_key`, zero `:`).
   - Persist `set_revision_posted_message(session, proposal_id, revision, posted_id)` when `posted_id is not None`.
   - On `CorePermissionDenied` / `404` / `410`: invalidate agent token cache; mark `PersonalDm.needs_resync = True` on `410`; raise for retryable transient errors per standard worker lease backoff.

#### E. `proposals/store.py`, Dual-DM Confirmation Routing & DM Deletion Handling
- **`origin` scoping:** `get_active_proposal`, `create_or_revise_proposal`, and `cancel_active_proposal` MUST filter strictly `Proposal.origin == "self"`. `get_proposal_detail`, `begin_proposal_decision`, and `finalize_proposal_decision` keep `Proposal.owner_user_id == actor_id`.
- **`BeginDecisionOut` additive fields:** Return `origin`, `requested_by_user_id`, `requested_by_name`, `request_reason` so Core knows `origin == "member_request"` during Branch A cancel and `_fallback_proposal_from_receipt`.
- **Recipient-distinct confirmation dedupe keys (`execution/queue.py:enqueue_personal_dm_confirmation`):**
  - Add `recipient_role: Literal["owner", "requester"] = "owner"`, `source_proposal_id: str | None = None`, and `suggestions: list[str] | None = None` parameters.
  - Dedupe key for `recipient_role == "owner"`: keep `f"dm_confirm:{proposal_id}:{revision}:{receipt_id}"` (backward-compatible!).
  - Dedupe key for `recipient_role == "requester"`: `f"dm_confirm:{proposal_id}:{revision}:{receipt_id}:requester:{user_id}"` (eliminates `ON CONFLICT DO NOTHING` collision when enqueueing both President and requester in the same TX!).
- **Dual-DM routing in `finalize_proposal_decision`:**
  - **Approve (`execution_status in ("succeeded", "failed")`):**
    1. Enqueue `recipient_role="owner"` confirmation for `proposal.owner_user_id` (passing `suggestions=execution_result.follow_up_suggestions` when `execution_status == "succeeded"`).
    2. If `proposal.origin == "member_request"` and `proposal.requested_by_user_id` is set and `!= proposal.owner_user_id` (and requester's `PersonalDm` exists), ALSO enqueue `recipient_role="requester"` confirmation for `proposal.requested_by_user_id` (passing `source_proposal_id` = member's `p1` UUID prefix, NEVER President's `p2`!).
  - **Decline (`decision == "cancel"`, `execution_status == "cancelled"`):**
    - In the first-cancel-receipt sync path (`proposal.status == "cancelled" and proposal.receipt_id is None and proposal.current_revision == revision`), persist `proposal.receipt_id = receipt_id` AND — if `proposal.origin == "member_request"` and `proposal.requested_by_user_id` is set and `!= proposal.owner_user_id` (and requester's `PersonalDm` exists) — enqueue `recipient_role="requester"` confirmation (`proposal_status="cancelled"`, summary `"Your organization President declined your request: <title>."`) BEFORE returning!
- **`run_personal_dm_confirmation` rendering (`agents/personal_dm_run.py`):**
  - When `recipient_role == "owner"`: existing `client_key = f"prop-{safe_pid}-r{revision}-{prop_status[:4]}"`, headline `"Done"` / `"Couldn't apply"`, `proposal_id=proposal_id`. If `payload.get("suggestions")` contains non-blank strings (`list[str]`), convert each (capped at `MAX_V2_SUGGESTIONS = 4`) deterministically to **`PersonalSuggestion(label=s.strip()[:80], message=s.strip()[:240])`** (`agents/personal_models.py:45-51`) before passing `suggestions=...` into `build_v2_reply_metadata(...)` (noting `_fit_metadata_budget` trims suggestions first to preserve the 4,096-byte Messaging limit).
  - When `recipient_role == "requester"`: `client_key = f"mreq-res-{safe_pid}-r{revision}-{prop_status[:4]}"` (strictly Schema v6 compliant!), headline `"Approved by President"` (`executed`) / `"Declined by President"` (`cancelled`) / `"Request couldn't be applied"` (`failed`), and `proposal_id=source_proposal_uuid_or_none` (NEVER `p2`, which would 404 for the member!).
- **`PersonalDm` deletion / removal (`api/personal_dms.py:delete_personal_dm`, `intake/handler.py:handle_personal_dm_removed`):**
  - When cancelling pending proposals for `owner_user_id == user_id`, for every cancelled row with `origin == "member_request"` and `requested_by_user_id` set (`!= owner_user_id`, requester `PersonalDm` exists), enqueue a `recipient_role="requester"` notification (dedupe key `f"dm_confirm:{proposal.id}:{proposal.current_revision}:dm_removed:{requested_by_user_id}"`, headline `"Request closed"`, body `"Your request couldn't be completed because the organization President's assistant session was reset. Please resubmit if still needed."`) so member requests never disappear silently.

#### F. Complete Engine Lockstep DTO, Tool, Action & Metadata Enumeration (`V3-M2a`)
All strict `extra="forbid"` updates required in `campusly-ai-engine` before or alongside `CAMS` V3-M2b:
1. **`core/v2_models.py`:**
   - Widen `OrganizerOrgContext`: add `can_manage_members: bool = False`, `can_manage_acting_presidents: bool = False`.
   - Add read DTOs: `OrgGroupSummaryOut`, `OrgGroupsListOut`, `OrgMemberListOut`, `OrgPowerAuditOut`, `PowerCatalogOut`.
   - Add all **15** typed `V2Action` models matching [Core Command Center V3-M2 §4](core-command-center-v3-m2.md#4-extended-v2action-catalog-15-new-actions--extraforbid) (with `allowed_variants=["execute"]`, `preferred_variant="execute"`, and `exclude_unset=True` in `serialize_v2_action` for `UpdateGroupKnowledgeAction`!).
   - Widen `HydratedEntities`: add `groups: list[HydratedGroupOut] = []`, `escalations: list[HydratedEscalationOut] = []`, `knowledge_items: list[HydratedKnowledgeOut] = []`, `org_members: list[HydratedOrgMemberOut] = []`, `presets: list[HydratedPowerPresetOut] = []`.
   - Widen `ProposalExecutionResultOut`: add `delivered_groups`, `failed_groups`, `affected_student_ids`, `closed_escalation_ids`, `closed_conflict_ids`, `knowledge_item_ids`, `handed_off_proposal_id`, `follow_up_suggestions`.
   - Widen `ProposalDetailOut` & `BeginDecisionOut`: add `origin`, `requested_by_user_id`, `requested_by_name`, `request_reason`.
2. **`core/client.py` (new per-call scoped methods):**
   - `list_org_groups(actor_id, org_id, limit=25)` → `GET /ai-tools/v2/orgs/{org_id}/groups` with scope `frozenset({"groups:manage_read"})` + `X-Campusly-Actor-Id`.
   - `list_org_members(actor_id, org_id)` → `GET /ai-tools/v2/orgs/{org_id}/members` with scope `frozenset({"org_members:read"})` + `X-Campusly-Actor-Id`.
   - `get_org_power_audit(actor_id, org_id, student_id=None, limit=20)` → `GET /ai-tools/v2/orgs/{org_id}/power-audit` with scope `frozenset({"org_members:read"})` + `X-Campusly-Actor-Id`.
   - `get_power_catalog(actor_id)` → `GET /ai-tools/v2/power-catalog` with scope `frozenset({"org_members:read"})` + `X-Campusly-Actor-Id`.
3. **`agents/personal_dm_run.py`:**
   - Extend `_ACTION_REQUIRED_POWER` / governance gating helper to cover all 27 actions (operational powers + `"org.manage_members"` via `org.can_manage_members` + `"org.real_president"` via `org.can_manage_acting_presidents` + `submit_president_request` for eligible non-President/non-Admin callers).
   - Add deterministic read tools in `_ScopedPersonalTools`: `list_org_groups`, `list_org_escalations` (local DB read strictly filtered to `can_manage_assistant == True` `group_id`s from Core), `list_group_knowledge` (local DB read filtered to same authorized `group_id`s), `list_org_members`, `get_org_power_audit`, `get_power_catalog`.
   - Update `PERSONAL_ASSISTANT_SYSTEM_PROMPT` to explain multi-group notices, zero-hop group ops, conversational delegation, and offering `submit_president_request` whenever a member hits a missing power or `not_group_leader` / `not_group_member`.
4. **`proposals/diff.py` & `proposals/personal_validation.py`:**
   - Add concise human-readable diff/summary formatters for all 15 new actions in `proposals/diff.py`.
   - Extend `build_v2_proposal_metadata` to optionally include `"origin": "member_request"` and `"requestedByName": "<name>"` (omitted when `origin == "self"` so V2 payloads remain byte-identical; `requestedByName` and `summary` deterministically truncated to stay strictly `<= 4096` UTF-8 bytes).

#### G. 3-Layer V1 `org_notice` Double-Extraction Guard
- `intake/triggers.py:classify`, `intake/handler.py:ingest_messages`, and `agents/leader_run.py:run_leader_statement` (placed **before** `close_escalation_by_message_seq` at `:144-156`) MUST immediately ignore any message whose `metadata` has `metadata.get("kind") == "org_notice"` OR `metadata.get("skipKnowledgeExtraction") is True` (preventing V1 knowledge double-extraction and preventing notices/escalation replies from spuriously closing reply escalations).

---

### 5.9 V3-S-M0 Updates (Slice 1): Core→AI Notifications (`0006`) & Scheduled Actions Lockstep

Extends §5 for [Core Composable Scheduled Actions Contract (`V3-S1`)](core-scheduler-v3.md) via **one append-only PostgreSQL migration (`0006_v3_scheduler_notifications`)** so Slice 1 (`V3-S1`) deploys, flag-enables, and tags (`v3-s1-verified`) independently. *(Slice 2 AI Engine `scheduled_routines` is explicitly deferred to a future milestone with its own M0 contract freeze and migration.)* All endpoints enforce `Cache-Control: no-store` and strict `extra="forbid"`.

#### A. Migration `0006_v3_scheduler_notifications` (off `0005_v3_m2_command_center`)
- **`runs` check constraints (`src/campusly_ai/db/models.py:80-92`):**
  - Extend `ck_runs_kind` with `'personal_dm_notification'`.
  - Extend `ck_runs_target_scope` so `'personal_dm_notification'` requires `personal_dm_user_id IS NOT NULL AND group_id IS NULL`.
- **Queue, worker & metadata wiring (`execution/queue.py`, `worker.py`, `agents/personal_dm_run.py`, `agents/personal_validation.py`):**
  - Add `'personal_dm_notification'` to `RunKind` (`execution/queue.py:18-25`) and explicit `claim_next` kind mapping (`execution/queue.py:550-562`).
  - Exempt `'personal_dm_notification'` alongside `'personal_dm_confirmation'` and `'personal_dm_inbound_card'` from `resyncing_personal_dms` blocking (`execution/queue.py:522-529`).
  - Enqueue helper `enqueue_personal_dm_notification`: `dedupe_key = f"dm_notify:{idempotency_key}"`, `sender = "core"`, `group_id = None`, `personal_dm_user_id = user_id`.
  - Dispatch in `worker.py` (`is_personal_dm` set + `elif lease.kind == "personal_dm_notification"` → `run_personal_dm_notification`).
  - Extend `build_v2_reply_metadata` (`src/campusly_ai/agents/personal_validation.py:157-175`) with optional `scheduled_action_id: str | None = None` → serialized as `"scheduledActionId"` when present (strictly `<= 4096` UTF-8 B; omitted when `None` so V2/V3-M2 payloads stay byte-identical).
  - Handler posts `metadata` v2 `kind: "reply"` via `_send_dm_message(deps, dm, client_key=f"sntf-{sha256_24}", ...)` (strictly `^[A-Za-z0-9._-]{1,128}$`, zero `:`), preserving structured `PersonalSuggestion(label=..., message=...)` chips (`<= 4`).

#### B. Endpoint: `POST /v1/personal-dms/{user_id}/notifications`
- **Scope:** `personal_dms:notify` (`Core -> AI` Ed25519 JWT; `Cache-Control: no-store` — already covered by `/v1/personal-dms` prefix in `api/app.py:120-139`).
- **Purpose:** Idempotent delivery of Core-originated `scheduled_action_events` alerts (succeeded, partial delivery, warning `group_create_failed`, failed, `paused_stale`, or auto-cancelled) without granting AI Engine any Core write scope.
- **Body (`PersonalDmNotificationInput`, `extra="forbid"`):**
```json
{
  "idempotency_key": "sae-9b2f7e44-1c12-4c22-8f1b-7b4d2a1c3f11",
  "headline": "Scheduled reminder paused",
  "body": "You updated Code Sprint (venue changed to C305). Your reminder shifted to Sun 16:00 and paused for review.",
  "severity": "warning",
  "scheduled_action_id": "9b2f7e44-1c12-4c22-8f1b-7b4d2a1c3f11",
  "activity_id": 42,
  "suggestions": [
    {
      "label": "Review & resume reminder",
      "message": "Review and resume scheduled action 9b2f7e44-1c12-4c22-8f1b-7b4d2a1c3f11"
    },
    {
      "label": "Cancel reminder",
      "message": "Cancel scheduled action 9b2f7e44-1c12-4c22-8f1b-7b4d2a1c3f11"
    }
  ]
}
```
  - `idempotency_key`: required str matching `^[A-Za-z0-9._-]{1,128}$`.
  - `headline`: trimmed non-blank `1..80` chars; `body`: trimmed non-blank `1..800` chars; `severity`: `"info" | "success" | "warning" | "error"`.
  - `scheduled_action_id`: optional UUID string (mapped to reply metadata `"scheduledActionId"`; omitted on informational member-requester notifications so non-owner requesters never receive owner-scoped `scheduled.vue` deep-links or owner-only Resume/Cancel chips).
  - `activity_id`: optional positive integer (`>= 1`).
  - `suggestions`: optional `list[NotificationSuggestionInput]` (`<= 4` items; `{ "label": 1..80, "message": 1..240 }`, `extra="forbid"`, allowing `message` to carry the exact `scheduled_action_id` cleanly while `label` stays short and readable).
- **Responses:**
  - `202 Accepted` on fresh enqueue (`{ "status": "queued", "idempotency_key": "..." }`);
  - `200 OK` on idempotent replay (`dedupe_key` already exists in `runs`);
  - `404 {"error": "personal_dm_not_found"}` when `PersonalDm` for `user_id` does not exist (Core handles `404` by calling `_ensure_personal_dm_for_user(target_user=recipient_user, force_resync=True)` and retrying!).

#### C. Lockstep DTOs, Recursive Serialization, Feature Flag & Personal DM Wiring (`V3-S1a`)
1. **`core/v2_models.py` (`extra="forbid"`):**
   - Add `ScheduleTrigger` union (`AtTimeTrigger`, `RelativeToEventTrigger` with `expected_resolved_run_at`, intra-bundle depth-1 `AfterScheduleTrigger`), `SchedulablePostGroupNoticeAction` (overriding `conversation_ids` `min_length=0` when `include_parent_created_group=True` + `linked_activity_id` + `expected_facts_version`), `SchedulableAction` union (14 operational actions), `ScheduleActionAction`, `RescheduleScheduledActionAction`, `CancelScheduledActionAction`, `ResumeScheduledActionAction` (all 3 management actions carrying required `expected_edit_rev: int >= 1`, with `RescheduleScheduledActionAction` matching H5 `PATCH` fields), `SchedulablePostNoticeRequestPayload`, and `ScheduleActionRequestPayload` (5th `MemberRequestInnerAction` variant).
   - **Recursive `exclude_unset=True` in `serialize_v2_action` (`core/v2_models.py:1203-1223`):** MUST recursively serialize nested `ScheduleActionAction.action` (`UpdateActivityAction.patch`, `UpdateGroupKnowledgeAction`), top-level `RescheduleScheduledActionAction` / `ResumeScheduledActionAction`, and `SubmitPresidentRequestAction` wrapping `ScheduleActionRequestPayload` with `exclude_unset=True` so no spurious `None` fields corrupt Core validation or C7 hashes.
   - Extend `canonicalize_v2_actions` (`:1226-1253`) with mutually exclusive **Schedule Creation Bundle** (`1..10` `schedule_action`, enforcing depth-1 `depends_on_ref`, `<= 1` versioned mutation per `activity_id`, no activity-linked notice chained after a fact-mutating parent on the same activity, and `<= 10` distinct Messaging targets across the bundle) and **Schedule Management Bundle** (`1..10` reschedule/cancel/resume with distinct `scheduled_action_id`s).
   - Widen existing read/validate/result DTOs in lockstep with `CAMS`:
     - `OrganizerActivityDetail`: add `facts_version: str` (`core/v2_models.py:1487`);
     - `HydratedActivity`: add `facts_version: str | None = None`;
     - `ValidateProposalResult` (`core/v2_models.py:1682`, wire `ValidateProposalOut`): add `expected_facts_versions: dict[str, str] = Field(default_factory=dict)`;
     - `HydratedEntities` (`core/v2_models.py:1669`): add `scheduled_actions: list[HydratedScheduledActionOut] = []`;
     - `ProposalExecutionResultOut`: add `scheduled_action_ids: list[str] = []`, `cancelled_scheduled_action_ids: list[str] = []`, `resumed_scheduled_action_ids: list[str] = []`.
   - Add exact scheduled-action DTOs matching [Core Composable Scheduled Actions Contract §3](core-scheduler-v3.md): `HydratedScheduledActionOut`, `ScheduledActionSummaryOut`, `ScheduledActionEventOut`, `ScheduledActionDetailOut`, `ScheduledActionsListOut`.
2. **`core/client.py` (new read-only `AI -> Core` methods — keyword-only `actor_id` matching existing convention):**
   - `list_scheduled_actions(org_id: int, *, actor_id: str, status: str | None = None, activity_id: int | None = None, limit: int = 50) -> ScheduledActionsListOut` → `GET /ai-tools/v2/orgs/{org_id}/scheduled-actions` (scope `schedules:read`).
   - `get_scheduled_action(org_id: int, scheduled_action_id: str, *, actor_id: str) -> ScheduledActionDetailOut` → `GET /ai-tools/v2/orgs/{org_id}/scheduled-actions/{id}` (scope `schedules:read`).
3. **Feature flag (`settings.py`):** `scheduler_slice1_enabled: bool = False` (`CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED`) gates exposing scheduling tools/prompts until `cams-h5` / Android APK ships (preventing older APKs from showing generic `"Approve"` for `schedule_action`).
4. **`agents/personal_dm_run.py`, `agents/personal_models.py`, `pydantic_ai_gateway.py`, `personal_prompts.py`, `proposals/diff.py`, `proposals/store.py`:**
   - Register read tools `list_scheduled_actions`, `get_scheduled_action` (requiring `activity.read_internal` on `org_id`) and widen proposal tool/output schemas to include the 4 Slice 1 `V2Action`s + 5th `submit_president_request` inner variant.
   - Extend `required_power_for_action` (`agents/personal_dm_run.py:96-166`) so `schedule_action` descends into `action` to check inner authority (and `reschedule`/`resume` check owner + inner authority; `cancel` checks `personal_assistant.use` / owner).
   - Populate `expected_resolved_run_at`, `expected_facts_version` (from `OrganizerActivityDetail.facts_version` / `ValidateProposalResult.expected_facts_versions`), and `expected_edit_rev` (from `get_scheduled_action` / `list_scheduled_actions`) during drafting, and always render exact resolved local campus time (`Asia/Shanghai`) in proposal summary & `proposals/diff.py`.
   - Document explicit prompt/tool instructions for handling notification suggestion chip prompts (`"Review and resume scheduled action <uuid>"`, `"Cancel scheduled action <uuid>"`) by fetching `get_scheduled_action` first and proposing `resume_scheduled_action` / `cancel_scheduled_action` with the live `edit_rev`.
   - Update `proposals/store.py` member-request helpers (`:495-666`) so `submit_president_request` wrapping `schedule_action` persists, displays, and cancels identically to V3-M2 member requests.

