# Core AI-Tools & Personal Assistant V2 HTTP Contract

**Status:** Frozen for V2-M0 (implemented in V2-M1/V2-M2/V2-UI, verified at `v2-verified`).
- **V3-M0 extension note:** Section 2 (`C6` `PermissionService` catalog & `PRESIDENT`-only rules), Section 4.1 (`GET /users/{id}/context` mandatory `X-Campusly-Actor-Id`, `MEMBER` role, `display_title`), Section 4.6 (`GET /students/search` power scope), and Section 6 (`PersonalDmOrgOut`, `ProposalDetailOut.missing_powers`) are superseded/extended by [Core Org Members, Dynamic Power Grants & V3 Auth Contract](core-org-powers-v3.md).
- **V3-M2-M0 extension note:** The strict `extra="forbid"` `V2Action` union (+15 actions), `OrganizerOrgContext` / `PersonalDmOrgOut` (`can_manage_members`, `can_manage_acting_presidents`), `HydratedEntities` (`groups`, `escalations`, `knowledge_items`, `org_members`, `presets`), `ProposalExecutionResultOut`, `ProposalDetailOut` / `AIBeginDecisionOut` (`origin`, `requested_by_*`, `request_reason`), and two-phase external execution rules are authoritatively extended in lockstep by [Core Command Center, Multi-Group Notices & Member-Request Contract (`V3-M2`)](core-command-center-v3-m2.md).
**Companion contracts:**
- [Core AI-Tools V1 Contract (`AI -> Core`)](core-ai-tools.md) (unchanged; V2 is strictly additive)
- [AI Engine HTTP API & Messaging Metadata Contract](engine-api.md) (Section 5 — V2 `Core -> AI` & `metadata` v2)
- [Personal Assistant V2 Design](../specs/2026-12-23-personal-assistant-v2-design.md)

**Mount paths on `CAMS` FastAPI:**
- Internal `AI -> Core` routes: `/ai-tools/v2/*` (plus V1 `POST /ai-tools/v1/agents/{agent_sub}/credential` extended for `pa-<user_id>`). Never exposed under `/api`.
- User-facing `H5 -> Core` routes: `/api/messaging/assistant/*` and `PATCH /api/activities/{activity_id}` (normal Campusly user session JWT).

**Security invariant:** Every `/ai-tools/v2/*` route is **strictly read-only or dry-run validation**. AI Engine NEVER receives write scopes on Core. All mutations execute locally inside Core in one PostgreSQL transaction triggered solely by an authenticated organizer tapping a decision button (`POST /api/messaging/assistant/proposals/{proposal_id}/decisions`), verified against `PermissionService` (`C6`) and persisted atomically with `ai_approval_receipts` (`C7`) and idempotency keys (`C10`).

---

## 1. Canonical Identifiers, Auth & Hashing

- **Personal DM `agent_sub`:** `"pa-<users.id>"` (matching `^pa-[A-Za-z0-9._-]{1,124}$`), one dedicated Messaging `kind=agent` principal per eligible organizer.
  - V1 `POST /ai-tools/v1/agents/{agent_sub}/credential` (scope `agents:credential`) is extended to mint `messaging+jwt` (`kind: "agent"`, scopes `events:consume history send members:read`, `exp - iat <= 600s`, `Cache-Control: no-store`) for any `agent_sub` registered in active `ai_personal_dms` whose owner currently passes `PermissionService.can(user, "personal_assistant.use")`. Returns `404` if unregistered and `403 {"error": "permission_denied"}` if the owner's organizer role was revoked.
- **`org_id`:** integer `organizations.id` on `/ai-tools/v2/*` and `/api/*` user routes (consistent with Core's existing `/api/activities` and `/api/messaging` endpoints); canonical string `"org-<id>"` remains on V1 `/ai-tools/v1/*` routes.
- **`actor_id`:** canonical `users.id` string. On every user-scoped `/ai-tools/v2/*` route, AI Engine MUST pass `X-Campusly-Actor-Id: <user_id>` (derived from trusted `personal_dms.owner_user_id`, never from model output). Core re-verifies `PermissionService` on every call; missing header returns `400 {"error": "actor_required"}`, unauthorized returns `403 {"error": "permission_denied"}`.
- **Canonical `content_hash` (`C7`):**
  - `SHA-256` hex digest (lowercase 64 chars) over canonical UTF-8 JSON (`sort_keys=True, separators=(",", ":"), ensure_ascii=False`) of:
    ```json
    {
      "proposal_id": "<uuid>",
      "revision": 2,
      "org_id": 12,
      "variant": "publish",
      "actions": [ ...exact ordered action objects... ]
    }
    ```
  - For single-button proposals (everything except publish-ready `create_activity_bundle`), `variant` is `"execute"`. For `create_activity_bundle`, `variant` is `"draft"` or `"publish"`.
- **Idempotency key (`C10`):** `f"{proposal_id}:{revision}:{variant}"`, uniquely enforced on `ai_approval_receipts` inside the same Core PostgreSQL transaction as the business mutation(s).
- **Strict allowlists:** All request and response models on both sides enforce `extra="forbid"`. Error envelope: `{"error": "<code>", "message": "<human-readable>"}`.

---

## 2. `C6` `PermissionService` Power Catalog (Core)

Centralized in `app/services/permission_service.py`:

| Power | V2 Grant Rule |
| --- | --- |
| `personal_assistant.use` | `user.user_type == ADMIN`, or active `OrganizationRole(role=PRESIDENT, is_active=True)` (both `is_acting=False` and `is_acting=True`) in at least one active organization |
| `activity.read_internal` | `ADMIN`, or active `PRESIDENT` (real or acting) of `org_id` |
| `activity.create` | `ADMIN`, or active `PRESIDENT` (real or acting) of `org_id` |
| `activity.edit` | `ADMIN`, or active `PRESIDENT` (real or acting) of `activity.org_id` |
| `activity.publish` | `ADMIN`, or active `PRESIDENT` (real or acting) of `activity.org_id` |
| `attendance.read_stats` | `ADMIN`, or active `PRESIDENT` (real or acting) of `activity.org_id` |
| `attendance.manage` | `ADMIN`, or active `PRESIDENT` (real or acting) of `activity.org_id` |
| `volunteer.manage` | `ADMIN`, or active `PRESIDENT` (real or acting) of `activity.org_id` |

`VICE_PRESIDENT` and `MEMBER` hold none of these powers in V2. Future delegated permissions extend `PermissionService` only.

---

## 3. Typed V2 Action Catalog (`extra="forbid"`)

A proposal revision contains `actions`: an ordered list of **1 to 10** typed action objects discriminated by `"type"`. All timestamps are timezone-aware UTC ISO-8601 strings; all dates are ISO `YYYY-MM-DD`.

### Questionnaire Question Object (`QuestionnaireQuestion`)
Aligned verbatim with Core's `RegistrationService._validate_questionnaire_answers` and `cams-h5` `CreateQuestionPayload`:
```json
{
  "id": "q1",
  "type": "text",
  "label": "Why do you want to join?",
  "required": true,
  "max_length": 500,
  "options": null,
  "min": null,
  "max": null
}
```
- `type`: `"text" | "single_choice" | "multiple_choice" | "boolean" | "url" | "number"`.
- `options`: required non-empty list of distinct non-blank strings (`2..20`) for `single_choice`/`multiple_choice`; must be omitted/`null` otherwise.

### Session Spec Object (`SessionSpec`)
```json
{
  "session_date": "2026-12-26",
  "start_time": "2026-12-26T06:00:00Z",
  "end_time": "2026-12-26T09:00:00Z",
  "location": "Engineering Hall B201"
}
```

### Action Types

| `type` | Required Core Power | Payload Fields (`extra="forbid"`) |
| --- | --- | --- |
| `create_activity_bundle` | `activity.create` (+ `activity.publish` if `variant == "publish"`) | `title` (3..255), `type` (`GENERAL\|COMPETITION\|WORKSHOP\|SEMINAR\|VOLUNTEER`), `description?`, `category?` (<=100), `entry_mode` (`REGISTERED\|WALK_IN`, default `REGISTERED`), `max_participants?` (>0), `has_waitlist` (bool, default `false`), `waitlist_max?` (>0), `registration_open?`, `registration_close?`, `priority_departments` (`list[CST\|IET\|AI\|EIE\|OTHERS]`), `priority_academic_levels` (`list[BACHELOR\|MASTER\|PHD]`), `required_platform_for_competition?` (`HACKERRANK\|LEETCODE\|CODEFORCES\|CODECHEF\|CUSTOM`), `requires_approval` (bool, default `false`), `questionnaire_schema` (`{"questions": list[QuestionnaireQuestion]}` or `{}`), `reviewer_emails` (`list[str]`), `sessions` (`list[SessionSpec]`, 0..20), `create_group` (bool, default `true`), `cloned_from_activity_id?` (int, metadata/attribution only). Team fields, stamp rules, and certificates are rejected. |
| `update_activity` | `activity.edit` | `activity_id` (int), `expected_version` (str), `patch` (object with at least one editable field from `PATCH /api/activities/{id}` below). |
| `publish_activity` | `activity.publish` | `activity_id` (int), `expected_version` (str), `create_group` (bool, default `true`). |
| `add_session` | `activity.edit` | `activity_id` (int), `expected_version` (str), `session` (`SessionSpec`). |
| `update_session` | `activity.edit` | `activity_id` (int), `session_id` (int), `expected_version` (str), `session` (`SessionSpec`). |
| `delete_session` | `activity.edit` | `activity_id` (int), `session_id` (int), `expected_version` (str). |
| `create_attendance_window` | `attendance.manage` | `activity_id` (int), `session_id` (int), `attendance_mode` (`STATIC_QR\|VOLUNTEER`), `is_live` (bool), `duration_minutes?` (1..60 when `is_live=true`), `opens_at?` & `closes_at?` (when `is_live=false`). |
| `extend_attendance_window` | `attendance.manage` | `activity_id` (int), `window_id` (int), `additional_minutes` (1..120). |
| `activate_attendance_window` | `attendance.manage` | `activity_id` (int), `window_id` (int). |
| `deactivate_attendance_window` | `attendance.manage` | `activity_id` (int), `window_id` (int). |
| `assign_session_volunteers` | `volunteer.manage` | `activity_id` (int), `session_id` (int), `student_ids` (`list[int]`, 1..50 distinct positive ints). |
| `remove_session_volunteer` | `volunteer.manage` | `activity_id` (int), `session_id` (int), `student_id` (int). |

**Bundle composition rule:** `create_activity_bundle` MUST be the sole action in its proposal (1 action). Other actions may be bundled (1..10 actions) within the same `org_id` — e.g., `[update_activity, update_session]` or `[create_attendance_window, assign_session_volunteers]`.

---

## 4. `AI -> Core` Endpoints (`/ai-tools/v2/*` — Read-Only & Dry-Run Validate)

Authentication: `Authorization: Bearer <AI->Core Ed25519 JWT>` (`aud: campusly-core-ai-tools-v1`, `exp - iat <= 300s`). All user-scoped routes require `X-Campusly-Actor-Id: <user_id>`.

### 4.1 `GET /ai-tools/v2/users/{user_id}/context`
- **Scope:** `users:context`
- **Response `200` (`OrganizerContextOut`):**
```json
{
  "user_id": "u-pres-1",
  "name": "Chandra",
  "eligible": true,
  "is_admin": false,
  "default_timezone": "Asia/Shanghai",
  "organizations": [
    {
      "org_id": 12,
      "name": "CESS",
      "role": "PRESIDENT",
      "is_acting": false,
      "powers": [
        "personal_assistant.use",
        "activity.read_internal",
        "activity.create",
        "activity.edit",
        "activity.publish",
        "attendance.read_stats",
        "attendance.manage",
        "volunteer.manage"
      ]
    }
  ]
}
```
- Returns `404 {"error": "user_not_found"}` if user does not exist or is inactive.

### 4.2 `GET /ai-tools/v2/orgs/{org_id}/activities`
- **Scope:** `activities:manage_read` + `X-Campusly-Actor-Id` (`activity.read_internal` on `org_id`).
- **Query parameters:**
  - `q`: optional search query (`<= 128` chars; fuzzy case-insensitive match across `title`, `category`, `description`, `type`).
  - `statuses`: optional comma-separated `ActivityStatus` list (default: all statuses including `DRAFT`, `PUBLISHED`, `ACTIVE`, `COMPLETED`, `ARCHIVED`).
  - `session_date`: optional ISO `YYYY-MM-DD` (returns activities having a non-cancelled session on that date).
  - `from_date`, `to_date`: optional ISO `YYYY-MM-DD` range on sessions/activity period.
  - `upcoming_only`: optional bool (default `false`).
  - `limit`: int `1..50` (default `20`).
- **Response `200` (`OrgActivitiesListOut`):**
```json
{
  "org_id": 12,
  "activities": [
    {
      "id": 101,
      "org_id": 12,
      "title": "Code Sprint 2025",
      "type": "COMPETITION",
      "category": "Technology",
      "status": "COMPLETED",
      "entry_mode": "REGISTERED",
      "registration_mode": "INDIVIDUAL",
      "start_date": "2025-12-20T01:00:00Z",
      "end_date": "2025-12-20T09:00:00Z",
      "max_participants": 100,
      "registered_count": 94,
      "session_count": 1,
      "next_session_at": null,
      "updated_at": "2025-12-21T02:00:00Z"
    }
  ]
}
```
- Note: Activities with `registration_mode == "TEAM"` are returned with `"registration_mode": "TEAM"` so the assistant can transparently inform the organizer that team-mode edits/cloning are out of V2 scope if referenced.

### 4.3 `GET /ai-tools/v2/activities/{activity_id}`
- **Scope:** `activities:manage_read` + `X-Campusly-Actor-Id` (`activity.read_internal` on `activity.org_id`).
- **Response `200` (`OrganizerActivityDetailOut`):**
  Returns full organizer view including `DRAFT` activities:
  - Core fields: `id`, `org_id`, `org_name`, `title`, `description`, `category`, `type`, `status`, `entry_mode`, `registration_mode`, `max_participants`, `has_waitlist`, `waitlist_max`, `registration_open`, `registration_close`, `start_date`, `end_date`, `priority_departments`, `priority_academic_levels`, `required_platform_for_competition`, `requires_approval`, `questionnaire_schema`, `reviewer_emails`, `published_at`, `updated_at`.
  - Live counts: `registered_count`, `waitlist_count`, `pending_approval_count`.
  - Optimistic concurrency token: `version` (deterministic `"act-<16-hex>"` SHA-256 over `activity.updated_at`, `status`, core fields, and session IDs/timestamps).
  - `sessions[]`: `{ id, session_number, session_date, start_time, end_time, location, status, window_count, volunteer_count }`.
  - `linked_group_conversation_id`: optional UUID of linked V1 messaging group if any.

### 4.4 `GET /ai-tools/v2/activities/{activity_id}/attendance-report`
- **Scope:** `attendance:read` + `X-Campusly-Actor-Id` (`attendance.read_stats` on `activity.org_id`).
- **Query parameters:**
  - `session_id`: optional int (filter to one session).
  - `session_date`: optional ISO `YYYY-MM-DD`.
  - `include_unscanned_window_id`: optional int (if provided, includes up to 50 unscanned `{ student_id, student_number, name }` entries for that window; omitted by default to keep payloads tight).
- **Response `200` (`ActivityAttendanceReportOut`):**
```json
{
  "activity_id": 101,
  "org_id": 12,
  "title": "Python Workshop",
  "status": "ACTIVE",
  "entry_mode": "REGISTERED",
  "total_registered": 60,
  "sessions": [
    {
      "session_id": 501,
      "session_number": 1,
      "session_date": "2026-12-23",
      "location": "Engineering Hall B201",
      "start_time": "2026-12-23T06:00:00Z",
      "end_time": "2026-12-23T09:00:00Z",
      "status": "ACTIVE",
      "total_windows": 1,
      "completion_stats": {
        "completed_all": 44,
        "completed_partial": 0,
        "completed_none": 16
      },
      "windows": [
        {
          "window_id": 701,
          "window_number": 1,
          "attendance_mode": "VOLUNTEER",
          "opens_at": "2026-12-23T06:00:00Z",
          "closes_at": "2026-12-23T06:30:00Z",
          "is_active": true,
          "is_expired": false,
          "total_scanned": 44,
          "scan_percentage": 73.3
        }
      ],
      "volunteers": [
        {
          "student_id": 88,
          "university_id": "STU-2023-0012",
          "name": "Krishna Roy",
          "is_active": true,
          "is_on_shift": true,
          "total_scans": 24
        }
      ]
    }
  ],
  "unscanned_students": null
}
```

### 4.5 `GET /ai-tools/v2/orgs/{org_id}/attendance-report`
- **Scope:** `attendance:read` + `X-Campusly-Actor-Id` (`attendance.read_stats` on `org_id`).
- **Query parameters:**
  - `session_date`: optional ISO `YYYY-MM-DD` (e.g. today in `Asia/Shanghai`).
  - `activity_ids`: optional comma-separated list of up to 10 activity IDs.
  - At least one of `session_date` or `activity_ids` is required (`422` otherwise).
- **Response `200` (`OrgAttendanceReportOut`):**
  `{"org_id": 12, "session_date": "2026-12-23", "reports": [ ...ActivityAttendanceReportOut... ]}`

### 4.6 `GET /ai-tools/v2/students/search`
- **Scope:** `students:search` + `X-Campusly-Actor-Id` (`personal_assistant.use`).
- **Query parameters:** `q` (required, `2..100` chars), `limit` (`1..20`, default `10`).
- **Response `200` (`StudentSearchOut`):**
  Wraps Core's `VolunteerService.search_students` across all university students:
```json
{
  "query": "Krishna",
  "results": [
    {
      "student_id": 88,
      "university_id": "STU-2023-0012",
      "name": "Krishna Roy",
      "department": "CST",
      "year": 3
    }
  ],
  "total": 1
}
```

### 4.7 `POST /ai-tools/v2/proposals/validate`
- **Scope:** `proposals:validate` + `X-Campusly-Actor-Id`.
- **Purpose:** Strictly read-only dry-run validation of a candidate proposal before AI Engine persists/posts a Proposal Card. Runs Core's exact permission checks (`C6`), Pydantic/domain validators, session boundary & window overlap checks, optimistic `expected_version` lookup, and student/activity hydration without writing anything.
- **Body (`ValidateProposalInput`, `extra="forbid"`):**
```json
{
  "org_id": 12,
  "actions": [ ...1..10 typed actions... ]
}
```
- **Response `200` (`ValidateProposalOut`):**
```json
{
  "valid": true,
  "allowed_variants": ["publish", "draft"],
  "publish_blockers": [],
  "errors": [],
  "warnings": [],
  "expected_versions": {"101": "act-9f1a2b3c4d5e6f70"},
  "hydrated_entities": {
    "activities": [{"id": 101, "title": "Python Workshop", "status": "PUBLISHED"}],
    "sessions": [{"id": 501, "activity_id": 101, "session_number": 1, "session_date": "2026-12-23", "start_time": "2026-12-23T06:00:00Z", "end_time": "2026-12-23T09:00:00Z", "location": "Engineering Hall B201"}],
    "students": [{"student_id": 88, "university_id": "STU-2023-0012", "name": "Krishna Roy", "department": "CST", "year": 3}]
  }
}
```
- When `valid == false`, `errors` lists structured `{ "action_index": 0, "field": "opens_at", "code": "window_overlap", "message": "Overlaps with Window 1 (14:00–14:30)" }`.

---

## 5. New Organizer Endpoint in Core: `PATCH /api/activities/{activity_id}`

Available both to the regular H5 Activity Editor and to the Personal Assistant's transactional executor (`update_activity`).

- **Auth & Permission:** Normal user session JWT + `PermissionService.can(user, "activity.edit", activity)`.
- **Request (`ActivityUpdateRequest`, `extra="forbid"`):**
  Optional subset of: `title`, `description`, `category`, `type`, `entry_mode`, `max_participants`, `has_waitlist`, `waitlist_max`, `registration_open`, `registration_close`, `priority_departments`, `priority_academic_levels`, `required_platform_for_competition`, `requires_approval`, `questionnaire_schema`, `reviewer_emails`. At least one field must be provided. Rejects `registration_mode == "TEAM"` activities in V2 (`400 team_mode_unsupported`).
- **Status Guardrails:**
  - `DRAFT`: all fields above editable, subject to Core's existing invariants (`validate_walk_in_settings`, `validate_priority_settings`, `registration_open < registration_close`, questionnaire structure validation).
  - `PUBLISHED` / `ACTIVE`:
    - Editable: `title`, `description`, `category`, `registration_close` (must remain after `registration_open` and in the future if re-opening/extending), `max_participants` (`null` or `>= active_registration_count`), `has_waitlist`, `waitlist_max` (`null` or `>= current_waitlist_count`), `reviewer_emails`, `required_platform_for_competition` (only when `active_registration_count == 0`).
    - Rejected (`400`): changing `type`, changing `entry_mode`, reducing `max_participants` below active registrations, modifying `requires_approval` / `questionnaire_schema` / `priority_departments` / `priority_academic_levels` / `registration_open` once published with active registrations or after `registration_open` has passed.
  - `COMPLETED` / `CANCELLED` / `ARCHIVED`: rejected (`400 activity_not_editable`).
- **Post-Commit Side Effects (when `PUBLISHED` or `ACTIVE`):**
  1. Invalidate Redis keys `activity:{id}:details` and `activity:{id}:warmed`.
  2. Close read transaction and invoke V1's non-blocking `notify_activity_updated(activity_id, reason="activity_updated")` so V1 group assistants reconcile any conflicting leader statements.

---

## 6. Frozen `H5 -> Core` Personal Assistant Endpoints (`/api/messaging/assistant/*`)

All responses carry `Cache-Control: no-store`. Auth: normal Campusly user session JWT.

### 6.1 `POST /api/messaging/assistant/personal-dm`
- **Purpose:** Check eligibility and idempotently get-or-create the caller's private Personal Assistant DM (`human:<user_id> ↔ agent:pa-<user_id>`).
- **Body:** empty (`{}` or empty body).
- **Response `200` (`PersonalDmOut`):**
  - When eligible:
    ```json
    {
      "eligible": true,
      "conversation_id": "550e8400-e29b-41d4-a716-446655440010",
      "agent_sub": "pa-u-pres-1",
      "assistant_name": "Campusly Assistant",
      "default_timezone": "Asia/Shanghai",
      "organizations": [
        { "org_id": 12, "name": "CESS", "role": "PRESIDENT", "is_acting": false }
      ]
    }
    ```
  - When ineligible (student, VP, revoked president):
    ```json
    {
      "eligible": false,
      "conversation_id": null,
      "agent_sub": null,
      "assistant_name": null,
      "default_timezone": "Asia/Shanghai",
      "organizations": []
    }
    ```
- **Errors:** `503 {"error": "messaging_unavailable" | "assistant_unavailable"}` if Messaging or AI Engine is unreachable during first-time provisioning.

### 6.2 `GET /api/messaging/assistant/proposals/{proposal_id}`
- **Purpose:** Hydrate live, authoritative state for a Proposal Card rendered in `cams-h5`.
- **Behavior:** Core verifies caller is the proposal's owner (`owner_user_id == current_user.id`) and still passes `personal_assistant.use` (otherwise `403` / `404`), proxies `GET /v1/proposals/{proposal_id}` from AI Engine, and **overlays any locally committed `ai_approval_receipts` row** so the client always sees authoritative execution truth even if AI Engine missed a finalize callback.
- **Response `200` (`ProposalDetailOut`):**
```json
{
  "proposal_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "conversation_id": "550e8400-e29b-41d4-a716-446655440010",
  "org_id": 12,
  "org_name": "CESS",
  "revision": 2,
  "status": "pending_approval",
  "kind": "create_activity_bundle",
  "title": "Create Python Workshop",
  "summary": "1 session · Fri 26 Dec, 14:00–17:00 · B201 · 60 seats + waitlist",
  "cloned_from": {
    "activity_id": 88,
    "title": "Code Sprint 2025"
  },
  "changes_from_previous": [
    "Max participants: 50 → 60",
    "Session 1 start time: 14:00 → 14:30"
  ],
  "allowed_variants": ["publish", "draft"],
  "preferred_variant": "publish",
  "publish_blockers": [],
  "warnings": [],
  "expires_at": "2026-12-24T09:00:00Z",
  "created_at": "2026-12-23T09:00:00Z",
  "updated_at": "2026-12-23T09:02:00Z",
  "actions": [
    {
      "type": "create_activity_bundle",
      "title": "Python Workshop",
      "activity_type": "WORKSHOP",
      "category": "Technology",
      "entry_mode": "REGISTERED",
      "description": "Hands-on Python 3.12 workshop.",
      "max_participants": 60,
      "has_waitlist": true,
      "waitlist_max": 20,
      "registration_open": "2026-12-23T09:00:00Z",
      "registration_close": "2026-12-25T15:59:59Z",
      "priority_departments": ["CST", "AI"],
      "priority_academic_levels": [],
      "required_platform_for_competition": null,
      "requires_approval": false,
      "reviewer_emails": [],
      "questionnaire_questions": [],
      "create_group": true,
      "sessions": [
        {
          "session_date": "2026-12-26",
          "start_time": "2026-12-26T06:30:00Z",
          "end_time": "2026-12-26T09:00:00Z",
          "location": "Engineering Hall B201"
        }
      ]
    }
  ],
  "hydrated_entities": {
    "activities": [
      { "id": 88, "title": "Code Sprint 2025", "status": "COMPLETED" }
    ],
    "sessions": [],
    "students": []
  },
  "decision": null,
  "execution_result": null,
  "error": null
}
```
- `hydrated_entities`: uses the exact `HydratedEntitiesOut` schema from Section 4.7 (`activities`, `sessions`, `students`; extended additively in V3-M2 with `groups`, `escalations`, `knowledge_items`, `org_members`, and `presets` per [Core Command Center V3-M2 §6.1](core-command-center-v3-m2.md#61-hydratedentities-strict-extraforbid-all-new-lists-default-)), persisted per `ProposalRevision` from Core's dry-run validation (`POST /ai-tools/v2/proposals/validate`) and proxied verbatim on `GET /api/messaging/assistant/proposals/{proposal_id}` and `POST /api/messaging/assistant/proposals/{proposal_id}/decisions` (zero extra Core DB queries on read). Defaults to empty lists when no existing entities are referenced or on rare Step-3 finalize fallback when AI Engine is temporarily unreachable. Canonical `actions[]` remain strictly ID-only (`activity_id`, `session_id`, `student_ids` / `student_id`) so `C7` `content_hash` stays decoupled from display metadata.
- `status`: `"pending_approval" | "superseded" | "executing" | "executed" | "cancelled" | "failed" | "expired"`.
- When `status === "executed"`, `decision` is `{ "decision": "approve", "variant": "publish", "decided_at": "..." }` and `execution_result` is:
  ```json
  {
    "summary": "Created and published Python Workshop (1 session).",
    "activity_id": 105,
    "activity_status": "PUBLISHED",
    "created_session_ids": [601],
    "created_window_ids": [],
    "assigned_volunteer_student_ids": [],
    "group_conversation_id": "550e8400-e29b-41d4-a716-446655440099"
  }
  ```
- When `status === "failed"`, `error` is `{ "code": "stale_activity" | "validation_failed" | "window_overlap" | "permission_denied", "message": "..." }`.

### 6.3 `POST /api/messaging/assistant/proposals/{proposal_id}/decisions`
- **Purpose:** Record an authenticated organizer's approval or cancellation (`C7`), execute atomically in Core (`C10`), and sync result to AI Engine.
- **Body (`ProposalDecisionRequest`, `extra="forbid"`):**
```json
{
  "revision": 2,
  "decision": "approve",
  "variant": "publish"
}
```
  - `revision`: positive integer matching the exact card revision the user tapped.
  - `decision`: `"approve" | "cancel"`.
  - `variant`: required when `decision == "approve"` (`"publish" | "draft"` for `create_activity_bundle`, `"execute"` for all other proposals); must be omitted/`null` when `decision == "cancel"`.
- **Responses:**
  - `200 OK`: updated `ProposalDetailOut` (`status` = `"executed"` or `"cancelled"`, or idempotent replay of the exact same `(proposal_id, revision, decision, variant)`).
  - `403 {"error": "permission_denied"}`: user lost organizer power since the proposal was drafted.
  - `404 {"error": "proposal_not_found"}`: unknown proposal or belongs to another user.
  - `409 {"error": "proposal_superseded" | "proposal_already_decided" | "proposal_expired" | "proposal_executing" | "invalid_variant" | "stale_activity" | "window_overlap"}`: non-retryable state/optimistic conflict (response includes `current_proposal` when available so H5 refreshes the card immediately).
  - `422 {"error": "validation_failed"}`: Core domain validation failure.
  - `503 {"error": "assistant_unavailable"}`: AI Engine unavailable during `begin-decision` (no Core write occurred; safe to retry).

### 6.4 Core `ai_approval_receipts` (`C7`) & Reconciliation Guarantees
- Table `ai_approval_receipts`:
  - `id` (UUID PK), `proposal_id` (UUID), `revision` (int), `user_id` (FK `users.id`), `org_id` (FK `organizations.id`), `decision` (`approve | cancel`), `variant` (`draft | publish | execute | null`), `content_hash` (char 64), `idempotency_key` (unique str `f"{proposal_id}:{revision}:{variant or 'cancel'}"`), `execution_status` (`succeeded | failed | cancelled`), `execution_result` (JSONB), `error_code` (str?), `error_message` (str?), `ai_synced_at` (timestamptz?), `decided_at` (timestamptz).
  - `UNIQUE (proposal_id, revision, user_id)`.
- Every `approve` execution runs inside **one Core PostgreSQL transaction** (`ai_approval_receipts` + all business table mutations commit or roll back together).
- Core APScheduler runs `sweep_unsynced_proposal_receipts` to push any rows where `ai_synced_at IS NULL` to AI Engine's idempotent `POST /v1/proposals/{id}/finalize-decision` endpoint.
