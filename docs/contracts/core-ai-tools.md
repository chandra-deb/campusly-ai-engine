# Core AI-Tools HTTP Contract (`AI -> Core`)

**Status:** Frozen and implemented in `Campusly-Core` (`m3/core-ai-integration`, `29a80025`; extended with optional multi-role `parent_activity_id`/`role_label`/`related_roles` fields in `feat/related-activities-public-contract`).
**Mount path:** Mounted at root `/ai-tools/v1/*` on `CAMS` FastAPI (not under `/api`, so public `/api/*` reverse proxies never expose internal AI-tools routes and `CAMPUSLY_AI_CORE_BASE_URL=http://core:8000` works verbatim).
**Audience:** `campusly-core-ai-tools-v1`
**Authentication:** Ed25519 JWT (`alg: EdDSA`, `kid`, `iss: campusly-ai`, `exp - iat <= 300s`, `±5s` skew, exact space-separated `scope` claim).
**Error envelope:** `{"error": "<code>", "message": "<human-readable>"}` (`401 unauthorized`, `403 forbidden`, `404 *_not_found`, `503` when `AI_ENGINE_ENABLED=False`).

All responses MUST conform strictly to the field allowlists below. `campusly-ai-engine` validates responses with `extra="forbid"` so any accidental leak beyond the allowlist fails closed immediately.

### Canonical Identifier Formats (`CAMS` ↔ `campusly-ai-engine`)
- `group_id`: canonical UUID string of `messaging_groups.id` (e.g. `"550e8400-e29b-41d4-a716-446655440000"`).
- `org_id`: `"org-<organizations.id>"` (e.g. `"org-12"`), matching consistently across `PUT /v1/groups/{group_id}`, `GroupContext`, `PublicActivity`, and `ActivityRef`.
- `agent_sub`: `"org-<organizations.id>-assistant"` (e.g. `"org-12-assistant"`), matching `^[A-Za-z0-9._-]{1,128}$` with one multi-room `agent` principal per active organization.

---

## Endpoints

### 1. `GET /ai-tools/v1/groups/{group_id}`
- **Scope:** `groups:read`
- **Response `200` (`GroupContext`):**
```json
{
  "group_id": "550e8400-e29b-41d4-a716-446655440000",
  "org_id": "org-12",
  "conversation_id": "550e8400-e29b-41d4-a716-446655440001",
  "leaders": [
    {"sub": "u-chandra", "name": "Chandra"}
  ],
  "activity_ids": [101]
}
```
- `leaders` derives from live Messaging `human` members with `role == "manager"` filtered to active `users.name` rows.
- `activity_ids` returns only linked activities whose status is in `(PUBLISHED, ACTIVE, COMPLETED)` (unpublished drafts are excluded).
- **Errors:** `404` if group does not exist, is deleted, is not assistant-enabled, or is missing in Messaging; `503` if Messaging is unreachable.

### 2. `POST /ai-tools/v1/agents/{agent_sub}/credential`
- **Scope:** `agents:credential`
- **Body:** empty (0 bytes)
- **Response `200` (`AgentCredential`, `Cache-Control: no-store`):**
```json
{
  "token": "<ed25519 messaging+jwt>",
  "expires_at": "2026-12-22T12:05:00Z"
}
```
- Minted token MUST carry `typ: "messaging+jwt"`, `kind: "agent"`, `sub: <agent_sub>`, `aud: ["campusly-messaging-v1"]`, `exp - iat <= 600`, and scopes `events:consume history send members:read`. (`events:consume` is strictly forbidden on human and service tokens.)
- **Errors:** `404` if `agent_sub` does not match `^org-([1-9][0-9]*)-assistant$` or the target organization is missing/inactive.

### 3. `GET /ai-tools/v1/activities/{activity_id}/public`
- **Scope:** `activities:read`
- **Visible statuses:** `PUBLISHED`, `ACTIVE`, and `COMPLETED` only. `DRAFT`, `CANCELLED`, `ARCHIVED`, and missing IDs MUST return `404`.
- **Response `200` (`PublicActivity`):**
```json
{
  "id": 101,
  "org_id": "org-12",
  "title": "Code Sprint 2026",
  "description": "Bring a laptop with Python 3 installed.",
  "category": "Competition",
  "status": "PUBLISHED",
  "parent_activity_id": null,
  "role_label": "Participant",
  "related_roles": [
    {
      "id": 101,
      "role_label": "Participant",
      "status": "PUBLISHED",
      "entry_mode": "REGISTERED",
      "registration_mode": "INDIVIDUAL",
      "max_participants": 200,
      "max_teams": null,
      "current_participants": 166,
      "confirmed_team_count": 0,
      "has_waitlist": true,
      "requires_approval": false,
      "registration_open": "2026-12-01T00:00:00Z",
      "registration_close": "2026-12-24T23:59:00Z",
      "start_date": "2026-12-26T09:00:00Z",
      "end_date": "2026-12-26T17:00:00Z",
      "eligible_session_ids": [501]
    },
    {
      "id": 102,
      "role_label": "Audience",
      "status": "PUBLISHED",
      "entry_mode": "WALK_IN",
      "registration_mode": "INDIVIDUAL",
      "max_participants": null,
      "max_teams": null,
      "current_participants": 0,
      "confirmed_team_count": 0,
      "has_waitlist": false,
      "requires_approval": false,
      "registration_open": null,
      "registration_close": null,
      "start_date": "2026-12-26T09:00:00Z",
      "end_date": "2026-12-26T17:00:00Z",
      "eligible_session_ids": [501]
    }
  ],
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
  "stamp_rules": ["Innovation Stamps: 2 innovation stamps upon check-in and submission"]
}
```
- **Mode normalization (zero engine schema churn):**
  - `INDIVIDUAL` registered activity → `registration_mode: "individual"`, counts `ActivityRegistration(REGISTERED)` and `RegistrationWaitlist(WAITING)`.
  - `TEAM` activity → `registration_mode: "team"`, `team_size_min`/`team_size_max`, `max_participants = max_teams`, `remaining_spots` from `ActivityTeam(CONFIRMED | GRACE)`, `waitlist_length` from `ActivityTeam(WAITLISTED)`.
  - `WALK_IN` activity → `registration_mode: "walk_in"`, `max_participants: null`, `remaining_spots: null`, `has_waitlist: false`, `waitlist_length: 0`.
  - Cancelled sessions (`SessionStatus.CANCELLED`) are excluded from `sessions`.
  - Standalone activities return `parent_activity_id: null`, `role_label: null`, and `related_roles: []`. Clustered events expose only `PUBLIC_ACTIVITY_STATUSES` (`PUBLISHED`, `ACTIVE`, `COMPLETED`) in `related_roles`.
- **Explicit C5 exclusions (MUST NEVER appear):** reviewer emails, questionnaires and student answers, any student's registration/waitlist/check-in/attendance status, unpublished drafts, internal admin settings.

### 4. `GET /ai-tools/v1/activities/search?q=<query>&limit=<1..10>`
- **Scope:** `activities:read`
- **Response `200`:** `{"activities": [{"id": 101, "org_id": "org-12", "title": "Code Sprint 2026"}]}`
- Searches publicly visible activities (`PUBLISHED`, `ACTIVE`, `COMPLETED`) only; ranks title prefix ahead of title substring ahead of description substring.

### 5. `POST /ai-tools/v1/users/names`
- **Scope:** `users:names`
- **Body (`extra="forbid"`):** `{"subs": ["u-1", "u-2"]}` (max 100 items, each `<= 128` chars).
- **Response `200`:** `{"names": {"u-1": "Chandra", "u-2": "Shiva"}}` (active users' `users.name` only; never emails, student IDs, or roles).

### 6. `POST /ai-tools/v1/groups/{group_id}/notify-leaders`
- **Scope:** `leaders:notify`
- **Body (`extra="forbid"`):**
```json
{
  "kind": "escalation",
  "message_id": "550e8400-e29b-41d4-a716-446655440001",
  "summary": "Java submission eligibility",
  "idempotency_key": "esc-42"
}
```
- **Response `204`:** Idempotent per `(group_id, idempotency_key)` backed by PostgreSQL table `ai_leader_notifications`.
- **Push delivery status (DEFERRED per owner decision, 22 December 2026):** Core records and deduplicates the notification cleanly and logs a sanitized event without invoking `webpushr_service` until a concrete push notification provider is selected.
- **Errors:** `404` if `group_id` is missing, deleted, or not assistant-enabled.
