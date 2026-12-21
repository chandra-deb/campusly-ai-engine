# Core AI-Tools HTTP Contract (`AI -> Core`)

**Audience:** `campusly-core-ai-tools-v1`
**Authentication:** Ed25519 JWT (`alg: EdDSA`, `kid`, `iss: campusly-ai`, `exp - iat <= 300s`, exact space-separated `scope` claim).
**Error envelope:** `{"error": "<code>", "message": "<human-readable>"}` (or standard CAMS FastAPI error envelope).

All responses MUST conform strictly to the field allowlists below. `campusly-ai-engine` validates responses with `extra="forbid"` so any accidental leak beyond the allowlist fails closed immediately.

---

## Endpoints

### 1. `GET /ai-tools/v1/groups/{group_id}`
- **Scope:** `groups:read`
- **Response `200` (`GroupContext`):**
```json
{
  "group_id": "grp-code-sprint",
  "org_id": "org-cess",
  "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
  "leaders": [
    {"sub": "u-chandra", "name": "Chandra"}
  ],
  "activity_ids": [101]
}
```
- **Errors:** `404` if group does not exist or was deleted.

### 2. `POST /ai-tools/v1/agents/{agent_sub}/credential`
- **Scope:** `agents:credential`
- **Body:** empty (0 bytes)
- **Response `200` (`AgentCredential`):**
```json
{
  "token": "<ed25519 messaging+jwt>",
  "expires_at": "2026-12-22T12:05:00Z"
}
```
- Minted token MUST carry `kind: "agent"`, `sub: <agent_sub>`, `aud: ["campusly-messaging-v1"]`, `exp - iat <= 600`, and scopes `events:consume history send members:read`.
- **Errors:** `404` if `agent_sub` is not in Core's agent registry.

### 3. `GET /ai-tools/v1/activities/{activity_id}/public`
- **Scope:** `activities:read`
- **Response `200` (`PublicActivity`):**
```json
{
  "id": 101,
  "org_id": "org-cess",
  "title": "Code Sprint 2026",
  "description": "Bring a laptop with Python 3 installed.",
  "category": "Competition",
  "status": "PUBLISHED",
  "sessions": [
    {
      "starts_at": "2026-12-26T09:00:00Z",
      "ends_at": "2026-12-26T17:00:00Z",
      "venue": "Engineering Hall B201"
    }
  ],
  "registration_open": "2026-12-01T00:00:00Z",
  "registration_close": "2026-12-24T23:59:00Z",
  "max_participants": 200,
  "remaining_spots": 34,
  "has_waitlist": true,
  "waitlist_length": 0,
  "registration_mode": "individual",
  "team_size_min": null,
  "team_size_max": null,
  "stamp_rules": ["2 innovation stamps upon check-in and submission"]
}
```
- **Errors:** `404` for drafts, unpublished activities, or missing IDs.
- **Explicit C5 exclusions (MUST NEVER appear):** reviewer emails, questionnaires and student answers, any student's registration/waitlist/check-in/attendance status, unpublished drafts, internal admin settings.

### 4. `GET /ai-tools/v1/activities/search?q=<query>&limit=<1..10>`
- **Scope:** `activities:read`
- **Response `200`:** `{"activities": [{"id": 101, "org_id": "org-cess", "title": "Code Sprint 2026"}]}`
- Searches **published** activities only.

### 5. `POST /ai-tools/v1/users/names`
- **Scope:** `users:names`
- **Body:** `{"subs": ["u-1", "u-2"]}`
- **Response `200`:** `{"names": {"u-1": "Chandra", "u-2": "Lin"}}` (only Campusly `users.name`, never emails/IDs/roles).

### 6. `POST /ai-tools/v1/groups/{group_id}/notify-leaders`
- **Scope:** `leaders:notify`
- **Body:**
```json
{
  "kind": "escalation",
  "message_id": "550e8400-e29b-41d4-a716-446655440001",
  "summary": "Java submission eligibility",
  "idempotency_key": "esc-42"
}
```
- **Response `204`:** Idempotent by `idempotency_key`; sends push notification to all current leaders of `group_id` via Core's `send_push_to_user`.
