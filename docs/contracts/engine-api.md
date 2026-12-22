# AI Engine HTTP API & Messaging Metadata Contract

**Status:** Frozen for M1 (`Core -> AI` group lifecycle + `AI -> Messaging` metadata v1). M2 leader-panel endpoints are listed separately as `PROPOSED`.

Companion contract: [Core AI-Tools HTTP Contract (`AI -> Core`)](core-ai-tools.md).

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
| `actor_id` | Optional string identifying the initiating Core actor. |

Error responses use `{"error": "<code>"}`:
- `401 {"error": "unauthorized"}` — missing, malformed, expired, wrong-issuer, wrong-audience, wrong-alg, or unknown-`kid` JWT.
- `403 {"error": "forbidden"}` — valid JWT lacking the route's required scope.

---

## 2. Implemented Endpoints (M1)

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
| `sources` | array (`<= 6` items) | Each item has `label` (`<= 80` chars) and optional `activityId` (int) or `messageId` (UUID string, **included only for knowledge sourced in the current group**; omitted for cross-group same-org knowledge). |
| `suggestions` | array (`<= 4` items) | Quick-reply chips `{label (<= 60), message (<= 200)}`. |
| `topic` | optional string (`<= 80`) | Included when non-empty. |
| `activityId` | optional integer | Included when a single activity is targeted. |

### Messaging Schema v6 Metadata Wire Bounds (Enforced Client-Side & Server-Side)

- Top-level JSON object only (`dict`), canonical UTF-8 byte length `<= 4096`
- Maximum nesting depth `<= 6`, total object keys `<= 64`, key length `1..64`, array length `<= 64`, total JSON nodes `<= 128`
- Strict safe integers only (`|n| <= 2^53 - 1`); **no floats**; no NUL bytes or lone UTF-16 surrogates.

---

## 4. Proposed Endpoints (M2–M4 — Not Yet Implemented)

- **M2 (Leader Panel & Inline Undo):** `GET/POST/PATCH/DELETE /v1/groups/{group_id}/knowledge`, `GET /v1/groups/{group_id}/escalations`, `POST /v1/groups/{group_id}/escalations/{id}/dismiss`, `POST /v1/groups/{group_id}/conflicts/{id}/resolve`, `GET/PATCH /v1/groups/{group_id}/settings`.
- **M4 (DM Draft Reply):** `POST /v1/draft-reply` (scoped to organizations/groups the authenticated leader manages; never accesses Messaging DMs).
