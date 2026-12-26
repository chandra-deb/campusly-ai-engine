# Core Org Members, Dynamic Power Grants & V3 Auth Contract

**Status:** Frozen for **V3-M0** (unlocks **V3-M1a** `Campusly-Core` foundation, **V3-M1b** `campusly-ai-engine` + `CAMS` route alignment, and parallel **V3-UI** `cams-h5` Org Team & scoped assistant work).
**Companion contracts:**
- [V3 Org Members & Dynamic Powers Design](../specs/2026-12-25-v3-org-members-and-powers-design.md)
- [Core Command Center, Multi-Group Notices & Member-Request Contract (`V3-M2`)](core-command-center-v3-m2.md) *(activates `group_notice.send` as the 11th live operational power and extends `group_assistant.manage` to Personal DM zero-hop ops)*
- [Core AI-Tools & Personal Assistant V2 Contract](core-ai-tools-v2.md) (baseline extended by V3; zero breaking changes to V2 action payloads or C7 hashing)
- [AI Engine HTTP API & Messaging Metadata Contract](engine-api.md) (§5.7 V3-M1 & §5.8 V3-M2 updates)
- [V3 Frontend Implementation Guide (`cams-h5`)](../guides/frontend-v3-org-team-and-scoped-assistant-guide.md)

**Security, Schema & Rollout Invariants:**
- All **new** V3 request/response schemas and all `/ai-tools/v2/*` schemas enforce `extra="forbid"` (pre-existing legacy schemas in `app/schemas/activity.py` and `app/schemas/organization.py` are not retroactively tightened unless noted).
- **Error envelopes:**
  - `/ai-tools/v2/*` and `/api/messaging/assistant/*` keep the V2 `{"error": "<code>", "message": "<human-readable>"}` envelope.
  - `/api/organizations/*` uses `CAMS`'s existing `AppException` handlers (`app/api/exception_handlers.py:53-105`: `ValidationError` → `400`, `AuthorizationError` → `403`, `NotFoundError` → `404`, `ConflictError` → `409` with machine-readable `details: {"code": "<error_code>"}`), and FastAPI's standard `422` payload for Pydantic schema validation errors.
- **`Cache-Control: no-store`:** Extend `_is_no_store_messaging_path` (or a sibling helper) in `CAMS/app/main.py:197-232` so all `/api/organizations/power-catalog`, `/api/organizations/*/members*`, and `/api/organizations/*/power-audit` responses (including `4xx`/`5xx`) return `Cache-Control: no-store`.
- **Coordinated V3-M1a ↔ V3-M1b rollout rule for strict `extra="forbid"` AI Engine:** `campusly-ai-engine`'s V2 `OrganizerOrgContext` (`core/v2_models.py:607-614`) currently enforces `extra="forbid"` and `role: Literal["PRESIDENT", "ADMIN"]`. Therefore:
  - In **V3-M1a**, Core adds `display_title` / `powers` / `can_manage_members` on `/api/auth/me` and `/api/organizations/*`, and refactors `PermissionService`, **while keeping `/ai-tools/v2/users/{user_id}/context` wire-compatible with V2 AI Engine (omitting `display_title` and only returning `MEMBER` once V3-M1b AI Engine is deployed)**, **OR** the `v2_models.py` compatibility patch (`role: Literal["PRESIDENT", "MEMBER", "ADMIN"]`, `display_title: str | None = None`) is deployed to `campusly-ai-engine` **before** Core V3-M1a emits `display_title` or `role="MEMBER"` on `/ai-tools/v2/users/{user_id}/context`. Never deploy Core emitting new fields on `/ai-tools/v2/*` ahead of a strict `extra="forbid"` AI Engine consumer.
- Zero changes to `campusly-messaging-engine` Schema v6 (`f8-verified`) and zero changes to `campusly-ai-engine` PostgreSQL schema (`0004_v2_personal_assistant` remains head).

---

## 1. Central `POWER_CATALOG` & UX Presets (`CAMS`)

Single source of truth in `CAMS/app/services/power_catalog.py`.

### 1.1 Live Operational Powers (10 in V3-M1; 11 starting in V3-M2)

| `id` | `category` | `label` | `description` | `implies` | `risk_level` |
| --- | --- | --- | --- | --- | --- |
| `activity.read_internal` | `activities` | View internal activities | View drafts, internal settings, sessions, and registration counts | `[]` | `low` |
| `activity.create` | `activities` | Create draft activities | Create new draft activities (note: adding/editing sessions separately requires `activity.edit`; `activity_drafter` preset grants both) | `["activity.read_internal"]` | `medium` |
| `activity.edit` | `activities` | Edit activities & sessions | Edit draft/live activities, manage sessions, registration settings, and reviewers | `["activity.read_internal"]` | `medium` |
| `activity.publish` | `activities` | Publish activities | Publish draft activities and open them to students | `["activity.read_internal"]` | `high` |
| `attendance.read_stats` | `attendance` | View attendance stats | View check-in reports, window/session stats, student attendance progress, and org participation lookup | `["activity.read_internal"]` | `low` |
| `attendance.manage` | `attendance` | Manage attendance windows | Create, activate, deactivate, extend, and delete check-in windows | `["attendance.read_stats", "activity.read_internal"]` | `medium` |
| `volunteer.manage` | `volunteers` | Manage session volunteers | Assign and remove session volunteers and view volunteer scan stats | `["attendance.read_stats", "activity.read_internal"]` | `medium` |
| `registration.read` | `registrations` | View applications & roster | View pending/approved/waitlisted registrations, roster list, and questionnaire answers | `["activity.read_internal"]` | `low` |
| `registration.review` | `registrations` | Review applications | Approve or reject student activity applications | `["registration.read", "activity.read_internal"]` | `high` |
| `group_assistant.manage` | `group_assistant` | Manage group assistant | Create/enable/link/unlink org group assistants, draft DM replies, and manage group assistant settings, knowledge, escalations, and conflicts (in Leader Panel and, from V3-M2, Personal DM) for org groups you belong to | `["activity.read_internal"]` | `medium` |
| `group_notice.send` *(V3-M2)* | `group_assistant` | Publish group notices | Draft and publish official organization notices into org groups you lead ([V3-M2 contract](core-command-center-v3-m2.md)) | `["activity.read_internal"]` | `high` |

- **Derived meta-power (NEVER stored in `organization_power_grants`):** `personal_assistant.use` — computed dynamically by `PermissionService` (`True` iff active `ADMIN` OR user holds `>= 1` effective operational power in `>= 1` active org). Any write request attempting to store `personal_assistant.use` in `organization_power_grants` is rejected (`422` schema error).
- **Transitive closure rule:** `expand_implied_powers(direct_powers: Iterable[str]) -> frozenset[str]` computes the fixed-point union of `direct_powers` and every `POWER_CATALOG[p].implies`. Unknown power strings are rejected on write (`422`) and defensively ignored on DB read.
- **Canonical ordering:** Every serialized `powers` list across `PermissionService`, `/api/auth/me`, `/api/messaging/assistant/personal-dm`, `/ai-tools/v2/users/{user_id}/context`, and `/api/organizations/*` is **sorted alphabetically** (`tuple(sorted(...))` / `sorted(...)`).
- **Stored vs. effective powers:** `organization_power_grants` stores **explicitly granted** (`direct_powers`) rows. `PermissionService` always evaluates **effective powers** (`expand_implied_powers(direct_powers)`). Org-member APIs return both `direct_powers` (for editing checkboxes) and `effective_powers` (sorted, including derived `personal_assistant.use` when non-empty).

### 1.2 UX Presets (Pure Macro Bundles)

| `id` | `label` | `description` | `direct_powers` | `effective_powers` (sorted, operational) |
| --- | --- | --- | --- | --- |
| `event_ops` | Event Ops | Run live check-in windows, volunteers, attendance stats, and view registered roster | `["attendance.manage", "registration.read", "volunteer.manage"]` | `["activity.read_internal", "attendance.manage", "attendance.read_stats", "registration.read", "volunteer.manage"]` |
| `applications_reviewer` | Applications Reviewer | View and approve/reject student applications | `["registration.review"]` | `["activity.read_internal", "registration.read", "registration.review"]` |
| `activity_drafter` | Activity Drafter | Draft and edit activities & sessions without publishing | `["activity.create", "activity.edit"]` | `["activity.create", "activity.edit", "activity.read_internal"]` |
| `event_manager` | Event Manager | Full operational management across activities, attendance, reviews, and group assistant | `["activity.create", "activity.edit", "activity.publish", "attendance.manage", "volunteer.manage", "registration.review", "group_assistant.manage"]` *(plus `"group_notice.send"` from V3-M2)* | All 10 V3-M1 live operational powers (11 starting in V3-M2, sorted) |

*(Note: `event_ops` explicitly includes `registration.read` so Event Ops members can open `cams-h5`'s Attendance Roster page — which loads `GET /api/activities/{id}/registrations` — without hitting `403`, while keeping questionnaire-answer visibility explicitly authorized.)*

### 1.3 Post-V3-M1 Activation & Future Reserved Power IDs
- `V3-M2` (**activated in [Core Command Center V3-M2](core-command-center-v3-m2.md)**): `group_notice.send` (added to `POWER_CATALOG` and `event_manager` preset; zero DB migration)
- `V3-M3` *(reserved, not exposed until implemented)*: `special_check.manage`, `block.manage`, `export.read`, `activity.manage_lifecycle`
- `V3-M4` *(reserved, not exposed until implemented)*: `team.manage`

---

## 2. `CAMS` Append-Only Database Migration Contract (V3-M1a)

**Parent Alembic head:** `f3a9c2e4b718` (`add_v2_personal_assistant_tables.py`).
**New migration:** single append-only revision (e.g. `a9d4e7c2f510_add_org_members_and_power_grants.py`) with documented rollback (non-destructive on non-disposable DBs).

### 2.1 Changes to `organization_roles`
1. Add nullable cosmetic column:
   ```sql
   ALTER TABLE organization_roles
     ADD COLUMN display_title VARCHAR(64) NULL;
   ```
2. **Explicit Legacy `VICE_PRESIDENT` Data Migration (run before unique index):**
   - For any active row where `role = 'VICE_PRESIDENT'` AND an active `MEMBER` row already exists for `(org_id, student_id)`:
     - Update the existing active `MEMBER` row: `display_title = COALESCE(display_title, 'Vice President')`.
     - Deactivate the `VICE_PRESIDENT` row: `is_active = FALSE, deactivated_at = now()`.
   - For remaining active rows where `role = 'VICE_PRESIDENT'`:
     - Update in place: `role = 'MEMBER', display_title = COALESCE(display_title, 'Vice President')`.
   - Zero operational powers are granted during migration (fail-closed; preserves V2's zero-power status for `VICE_PRESIDENT`).
   - Keep PostgreSQL `orgrole` enum value `'VICE_PRESIDENT'` harmlessly in the DB type; APIs reject `'VICE_PRESIDENT'` on all writes.
3. **Deterministic Deduplication & Partial Unique Index on `organization_roles`:**
   - Before indexing, deactivate any duplicate active `(org_id, student_id, role, is_acting)` rows using one consistent tie-break: keep the **newest** row (`ORDER BY assigned_at DESC NULLS LAST, id DESC`), deactivate older duplicates (`is_active = FALSE, deactivated_at = now()`).
   - Create partial unique index:
     ```sql
     CREATE UNIQUE INDEX uq_org_roles_active_student_role
         ON organization_roles (org_id, student_id, role, is_acting)
         WHERE is_active = TRUE;
     ```
   - **Deliberate decision on `uq_org_roles_single_real_president`:** Do **NOT** add a single-real-president unique index in V3-M1a. Existing `admin_service.assign_president` (`admin_service.py:38-103`) does not deactivate prior real presidents and existing regression fixtures (`tests/factories.py:208-228`, `tests/test_registration/test_shared_priority.py:137-152`) insert multiple active real presidents in one org. Keep `admin_service` compatibility intact in V3-M1a; single-real-president enforcement belongs in a dedicated admin-assignment migration if desired later.
   - **Acting-president concurrency safety:** Because `uq_org_roles_active_student_role` now covers `(org_id, student_id, 'PRESIDENT', TRUE)`, `PUT /api/organizations/{org_id}/acting-president` (`organizations.py:138-161`) MUST handle `IntegrityError` (or lock via advisory lock `pg_advisory_xact_lock`) and return idempotent `200` on concurrent double-assign!

### 2.2 New Table `organization_power_grants`
```sql
CREATE TABLE organization_power_grants (
    id              SERIAL PRIMARY KEY,
    org_id          INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    student_id      INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    power           VARCHAR(64) NOT NULL,
    granted_by      VARCHAR NULL REFERENCES users(id) ON DELETE SET NULL,
    granted_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NULL,
    revoked_by      VARCHAR NULL REFERENCES users(id) ON DELETE SET NULL,
    revoked_at      TIMESTAMPTZ NULL,
    revoke_reason   VARCHAR(128) NULL
);

CREATE UNIQUE INDEX uq_org_power_grants_active
    ON organization_power_grants (org_id, student_id, power)
    WHERE revoked_at IS NULL;

CREATE INDEX idx_org_power_grants_student_org_active
    ON organization_power_grants (student_id, org_id)
    WHERE revoked_at IS NULL;

CREATE INDEX idx_org_power_grants_org_audit
    ON organization_power_grants (org_id, granted_at DESC, id DESC);
```

### 2.3 Companion Query Cleanup in `CAMS`
- `app/services/messaging_service.py:106,136` (`_PRINCIPAL_RESOLVE_SQL` & `_PRINCIPAL_SEARCH_SQL`): simplify role ranking to `PRESIDENT -> 1, MEMBER -> 2, ELSE -> 3`.

---

## 3. Refactored `PermissionService` (`C6 v3`) Exact Contract

Located in `CAMS/app/services/permission_service.py`. Replaces V2's hardcoded `_ALL_V2_POWERS_SET` and president-only `personal_assistant.use` special case.

### 3.1 `AuthorizedOrgContext`
```python
@dataclass(frozen=True)
class AuthorizedOrgContext:
    org_id: int
    name: str
    role: Literal["PRESIDENT", "MEMBER", "ADMIN"]
    is_acting: bool
    display_title: Optional[str]
    powers: tuple[str, ...]  # Alphabetically sorted effective powers (incl. personal_assistant.use)
    can_manage_members: bool  # True ONLY for real PRESIDENT (or org-owning ADMIN)
```

### 3.2 Resolution Rules (`now = datetime.now(timezone.utc)`)
1. **Inactive or `None` user:** zero powers everywhere.
2. **Platform `ADMIN`:** for every active `Organization`: `role="ADMIN"`, `is_acting=False`, `display_title=None`, `powers=tuple(sorted(ALL_OPERATIONAL_POWERS_SET | {POWER_PERSONAL_ASSISTANT_USE}))`, `can_manage_members=(org.created_by == user.id)`.
3. **Student with active `OrganizationRole(role=PRESIDENT, is_active=True)` in active `org_id`:**
   - If both a real (`is_acting=False`) and acting (`is_acting=True`) row exist, real takes precedence (`is_acting=False`).
   - `role="PRESIDENT"`, `is_acting=bool(row.is_acting)`, `display_title=row.display_title`, `powers=tuple(sorted(ALL_OPERATIONAL_POWERS_SET | {POWER_PERSONAL_ASSISTANT_USE}))`.
   - `can_manage_members = (not is_acting)` — **real President ONLY**.
4. **Student with active `OrganizationRole(role=MEMBER, is_active=True)` in active `org_id` (and not `PRESIDENT`):**
   - Query `organization_power_grants` where:
     `org_id == org_id AND student_id == student.id AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now)`.
   - Keep only IDs in `POWER_CATALOG`, compute `effective = expand_implied_powers(direct_grants)`.
   - If `effective` is empty → **zero operational powers** (omitted from `list_authorized_organizations()`; `personal_assistant.use` is `False`).
   - If `effective` is non-empty → `role="MEMBER"`, `is_acting=False`, `display_title=member_row.display_title`, `powers=tuple(sorted(effective | {POWER_PERSONAL_ASSISTANT_USE}))`, `can_manage_members=False`.
5. **`PermissionService.can(session, user, power, *, org_id=None, resource=None)`:**
   - Validates `power in (ALL_OPERATIONAL_POWERS_SET | {POWER_PERSONAL_ASSISTANT_USE})` (raises `ValueError` on unknown power).
   - If `power == POWER_PERSONAL_ASSISTANT_USE`:
     - If `org_id` or `resource` is supplied, checks `bool(await cls._resolve_user_org_powers(session, user, target_org_id))`.
     - Otherwise returns `True` iff `user.is_active` AND (`user.user_type == ADMIN` OR `bool(await cls.list_authorized_organizations(session, user))` — or equivalent single query checking active `PRESIDENT` OR active `MEMBER` with `>= 1` non-revoked, non-expired grant in an active org).
   - Otherwise resolves `target_org_id` from `org_id`/`resource` (rejecting mismatch), calls `await cls._resolve_user_org_powers(session, user, target_org_id)`, and returns `power in powers`.
6. **Governance helper methods (used by FastAPI dependencies built on `get_current_user`, NOT `require_student`!):**
   - `PermissionService.can_view_org_team(session, user, org_id) -> bool`: `True` for active real `PRESIDENT`, active `Acting President`, or org-owning `ADMIN` (`org.created_by == user.id`) of active `org_id`.
   - `PermissionService.can_manage_org_members(session, user, org_id) -> bool`: `True` ONLY for active real `PRESIDENT` (`role=PRESIDENT, is_acting=False, is_active=True`) or org-owning `ADMIN` (`org.created_by == user.id`) of active `org_id`. Returns `False` for Acting Presidents and all `MEMBER`s.

---

## 4. New `H5 -> Core` Org Members, Power Grants & Audit Endpoints (`/api/organizations/*`)

Auth: normal Campusly user session JWT via `get_current_user` (never `require_student`, so org-owning `ADMIN` works cleanly alongside student Presidents). All responses carry `Cache-Control: no-store`.

**Concurrency & Validation Rules for ALL Member/Power Writes (`POST /members`, `PATCH /members/{sid}`, `PUT /members/{sid}/powers`, `DELETE /members/{sid}`):**
- Serialize every write per `(org_id, student_id)` using a PostgreSQL transaction-scoped advisory lock (`SELECT pg_advisory_xact_lock(hashtextextended('org_member:' || :org_id || ':' || :student_id, 0))`) plus `SELECT ... FOR UPDATE` on any existing `organization_roles` rows for `(org_id, student_id)`. This eliminates races between concurrent `POST /members`, `PUT /powers`, `DELETE /members`, and `PUT /acting-president` (preventing orphan grants that could silently reactivate on re-add).
- Before computing grant diffs or inserting into `organization_power_grants`, mark any **expired-but-unrevoked** rows (`revoked_at IS NULL AND expires_at IS NOT NULL AND expires_at <= now`) for `(org_id, student_id)` as `revoked_at = now, revoked_by = NULL, revoke_reason = "expired"` inside the same transaction so `uq_org_power_grants_active` never collides with expired rows!
- **Input validation (`422` Pydantic errors):**
  - `powers` entries must contain **unique** power IDs (reject duplicates), every power ID must exist in `POWER_CATALOG` (explicitly rejecting `personal_assistant.use` and unknown strings), and every non-null `expires_at` / `preset_expires_at` MUST be timezone-aware and strictly in the future (`> now + 60s`).
  - `preset_id` (when non-null) must exist in `POWER_PRESETS`.

### 4.1 `GET /api/organizations/power-catalog`
- **Auth:** Any authenticated active user.
- **Response `200` (`PowerCatalogResponse`):**
```json
{
  "powers": [
    {
      "id": "attendance.manage",
      "category": "attendance",
      "label": "Manage attendance windows",
      "description": "Create, activate, deactivate, extend, and delete check-in windows",
      "implies": ["attendance.read_stats", "activity.read_internal"],
      "risk_level": "medium"
    }
  ],
  "presets": [
    {
      "id": "event_ops",
      "label": "Event Ops",
      "description": "Run live check-in windows, volunteers, attendance stats, and view registered roster",
      "direct_powers": ["attendance.manage", "registration.read", "volunteer.manage"],
      "effective_powers": ["activity.read_internal", "attendance.manage", "attendance.read_stats", "registration.read", "volunteer.manage"]
    }
  ]
}
```

### 4.2 `GET /api/organizations/{org_id}/members`
- **Auth:** `require_org_team_viewer(org_id)` (`PermissionService.can_view_org_team` — Real `PRESIDENT`, `Acting President`, or org-owning `ADMIN`).
- *(Note: Also update `GET /api/organizations/{org_id}/acting-president` in `organizations.py:96-108` to use `require_org_team_viewer(org_id)` so org-owning `ADMIN` has consistent read access to both Org Team tabs.)*
- **Response `200` (`OrgMemberListResponse`):**
```json
{
  "org_id": 12,
  "can_manage_members": true,
  "president": {
    "student_id": 10,
    "university_id": "STU-2022-0001",
    "name": "Chandra",
    "display_title": null,
    "assigned_at": "2026-09-01T00:00:00Z"
  },
  "acting_presidents": [
    {
      "student_id": 42,
      "university_id": "STU-2023-0042",
      "name": "Sarah Lin",
      "assigned_by_user_id": "u-pres-1",
      "assigned_at": "2026-12-20T08:00:00Z"
    }
  ],
  "members": [
    {
      "student_id": 88,
      "university_id": "STU-2023-0012",
      "name": "Rahim Ahmed",
      "department": "CST",
      "year": 3,
      "display_title": "Event Ops Lead",
      "is_also_acting_president": false,
      "assigned_at": "2026-12-25T10:00:00Z",
      "direct_powers": [
        {
          "power": "attendance.manage",
          "granted_at": "2026-12-25T10:00:00Z",
          "expires_at": null
        },
        {
          "power": "registration.read",
          "granted_at": "2026-12-25T10:00:00Z",
          "expires_at": null
        },
        {
          "power": "volunteer.manage",
          "granted_at": "2026-12-25T10:00:00Z",
          "expires_at": null
        }
      ],
      "effective_powers": [
        "activity.read_internal",
        "attendance.manage",
        "attendance.read_stats",
        "personal_assistant.use",
        "registration.read",
        "volunteer.manage"
      ]
    }
  ]
}
```
- `president`: nullable (`null` if org currently has no active real `PRESIDENT` row); when multiple exist in legacy data, picks newest `assigned_at DESC NULLS LAST, id DESC`.
- `assigned_at` on `president` and `members[]`: `Optional[datetime]` (matches nullable DB column `organization_roles.assigned_at`).

### 4.3 `POST /api/organizations/{org_id}/members`
- **Auth:** `require_org_team_manager(org_id)` (`PermissionService.can_manage_org_members` — **Real `PRESIDENT` only** + org-owning `ADMIN`).
- **Request (`OrgMemberAddRequest`, `extra="forbid"`):**
```json
{
  "student_id": 88,
  "display_title": "Event Ops Lead",
  "preset_id": "event_ops",
  "powers": null,
  "expires_at": null
}
```
  - `display_title`: optional trimmed string `<= 64` chars (blank normalized to `null`).
  - `preset_id` (`Optional[str]`) and `powers` (`Optional[list[str]]`, unique catalog IDs) cannot both be non-null (`422`); both may be `null` (or `powers: []`) to add a `0`-power regular member.
  - `expires_at`: optional timezone-aware UTC timestamp (`> now + 60s`), applied to initial grants when non-empty.
- **Business errors (Core `AppException` with `details.code`):**
  - `404` `student_not_found`: unknown `student_id`.
  - `400` `student_inactive`: student's linked `User.is_active == False`.
  - `400` `cannot_modify_president`: student holds an active real `PRESIDENT` role for `org_id`.
  - `409` `already_member`: student already holds an active `MEMBER` role for `org_id`.
- **Reactivation:** If the student has a previously deactivated `MEMBER` row (and no active `MEMBER` row), inserts a fresh active `MEMBER` row (preserving historical audit rows) and applies the requested initial powers cleanly (after revoking any stale expired grants).
- **Response `201 Created`:** `OrgMemberDetailResponse`.

### 4.4 `PATCH /api/organizations/{org_id}/members/{student_id}`
- **Auth:** `require_org_team_manager(org_id)`.
- **Purpose:** Update a member's cosmetic `display_title` without modifying power grants.
- **Request (`OrgMemberUpdateRequest`, `extra="forbid"`):** `{"display_title": "Media Lead"}` (nullable `<= 64` chars).
- **Errors:** `404 member_not_found` if student is not an active `MEMBER` of `org_id`.
- **Response `200 OK`:** `OrgMemberDetailResponse`.

### 4.5 `PUT /api/organizations/{org_id}/members/{student_id}/powers`
- **Auth:** `require_org_team_manager(org_id)`.
- **Purpose:** Atomically replace an active member's complete `direct_powers` set in one transaction.
- **Request (`OrgMemberPowersReplaceRequest`, `extra="forbid"`):**
```json
{
  "preset_id": null,
  "preset_expires_at": null,
  "powers": [
    { "power": "attendance.manage", "expires_at": null },
    { "power": "volunteer.manage", "expires_at": "2027-01-15T15:59:59Z" }
  ]
}
```
  - **Schema validation (`422`):**
    - Exactly one of `preset_id` (non-null) OR `powers` (non-null list; may be `[]` to clear all powers) MUST be provided (`preset_id` + `powers` both null or both non-null → `422`).
    - `preset_expires_at` may only be set when `preset_id` is non-null (`422` otherwise).
    - All power IDs must be unique and valid `POWER_CATALOG` operational IDs (rejecting `personal_assistant.use`).
    - All non-null `expires_at` / `preset_expires_at` must be timezone-aware and `> now + 60s`.
  - **Errors:** `404 member_not_found` if student is not an active `MEMBER` of `org_id`.
  - **Transaction logic (under per-member advisory lock + `FOR UPDATE`):**
    1. First mark any expired-but-unrevoked rows (`revoked_at IS NULL AND expires_at <= now`) with `revoked_at = now, revoke_reason = "expired"`.
    2. Compare remaining active rows against target set:
       - Removed powers → set `revoked_at = now, revoked_by = caller.id, revoke_reason = "replaced"`.
       - Unchanged power with changed `expires_at` → revoke old row (`revoked_at = now, revoked_by = caller.id, revoke_reason = "expiry_updated"`) + insert fresh row with new `expires_at` (clean immutable audit history!).
       - Newly added powers → insert fresh row (`granted_by = caller.id, granted_at = now, expires_at = ...`).
       - Unchanged power with identical `expires_at` → untouched.
- **Response `200 OK`:** `OrgMemberDetailResponse`.

### 4.6 `DELETE /api/organizations/{org_id}/members/{student_id}`
- **Auth:** `require_org_team_manager(org_id)`.
- **Behavior (single transaction under per-member advisory lock + `FOR UPDATE`):**
  - Rejects removing an active real `PRESIDENT` (`400 cannot_remove_president`).
  - Rejects if student currently holds an active `Acting President` role (`409 acting_president_active`, message: `"Revoke acting president status before removing this member."`).
  - Idempotently deactivates any active `MEMBER` row (`is_active = FALSE, deactivated_at = now`) AND revokes every active row in `organization_power_grants` for `(org_id, student_id)` (`revoked_at = now, revoked_by = caller.id, revoke_reason = "member_removed"`).
- **Response `204 No Content`**.

### 4.7 `GET /api/organizations/{org_id}/power-audit`
- **Auth:** `require_org_team_viewer(org_id)` (Real `PRESIDENT`, `Acting President`, or org-owning `ADMIN`).
- **Query params:** `student_id?` (optional filter), `limit` (`1..100`, default `30`).
- **Response `200` (`OrgPowerAuditResponse`):**
  Ordered by `GREATEST(granted_at, COALESCE(revoked_at, granted_at)) DESC, id DESC`:
```json
{
  "org_id": 12,
  "entries": [
    {
      "id": 401,
      "student_id": 88,
      "student_name": "Rahim Ahmed",
      "university_id": "STU-2023-0012",
      "power": "attendance.manage",
      "granted_by_user_id": "u-pres-1",
      "granted_by_name": "Chandra",
      "granted_at": "2026-12-25T10:00:00Z",
      "expires_at": null,
      "revoked_by_user_id": null,
      "revoked_by_name": null,
      "revoked_at": null,
      "revoke_reason": null
    }
  ]
}
```

---

## 5. Additive Extensions to Existing `H5 -> Core` Endpoints

### 5.1 `GET /api/auth/me` (`CAMS/app/schemas/user.py:43-53`, `user_service.py:170-194`)
- **Active-org filter fix:** `user_service.get_me_data` MUST join `Organization` and filter `Organization.is_active == True` (fixing the pre-existing leak of roles from inactive organizations!).
- Extend `MeOrganizationRole` (student users; platform `ADMIN` continues using the Admin surface rather than student Manage pages, so `organization_roles` remains student-scoped):
```json
{
  "org_id": 12,
  "org_name": "CESS",
  "role": "MEMBER",
  "is_active": true,
  "is_acting": false,
  "display_title": "Event Ops Lead",
  "powers": [
    "activity.read_internal",
    "attendance.manage",
    "attendance.read_stats",
    "personal_assistant.use",
    "registration.read",
    "volunteer.manage"
  ],
  "can_manage_members": false
}
```
- Real `PRESIDENT` (`is_acting=False`): sorted all operational powers + `personal_assistant.use`; `can_manage_members: true`.
- `Acting President` (`role="PRESIDENT", is_acting=True`): sorted all operational powers + `personal_assistant.use`; `can_manage_members: false`.
- `MEMBER` with `0` active grants: `powers: []`, `can_manage_members: false`.
- `MEMBER` with `>= 1` active grants: sorted effective powers + `personal_assistant.use`; `can_manage_members: false`.
- **Deduplication rule:** If a student holds BOTH `MEMBER` and `Acting President` in the same active org, emit one deduped entry with the higher effective role (`role="PRESIDENT", is_acting=True`, full operational powers, `can_manage_members: false`).

### 5.2 `POST /api/messaging/assistant/personal-dm` (`PersonalDmOut`)
Extend `PersonalDmOrgOut`:
```json
{
  "org_id": 12,
  "name": "CESS",
  "role": "MEMBER",
  "is_acting": false,
  "display_title": "Event Ops Lead",
  "powers": [
    "activity.read_internal",
    "attendance.manage",
    "attendance.read_stats",
    "personal_assistant.use",
    "registration.read",
    "volunteer.manage"
  ]
}
```
- `role`: widened from `Literal["PRESIDENT", "ADMIN"]` → `Literal["PRESIDENT", "MEMBER", "ADMIN"]`.
- `eligible`: `True` whenever `PermissionService.can(session, caller, "personal_assistant.use")` is `True`.

### 5.3 `GET /api/messaging/assistant/proposals/{proposal_id}` (`ProposalDetailOut`) & Mid-Flight Revocation
Add additive field: `missing_powers: list[str] = Field(default_factory=list)`.
- On `status == "pending_approval"` proposals, Core parses `actions[]` into typed `V2Action` objects (`TypeAdapter(list[V2Action]).validate_python(actions)`) and evaluates `PermissionService.can(session, caller, power, org_id=proposal.org_id)`:
  - **For `create_activity_bundle`:**
    - If `activity.create` is missing → `missing_powers = ["activity.create"]` (approval disabled; `Cancel` remains available).
    - If `activity.create` is held AND `activity.publish` is missing AND `"publish" in allowed_variants` → strip `"publish"` from `allowed_variants` (leaving `["draft"]`), set `preferred_variant = "draft"`, append `"Missing activity.publish permission."` to `publish_blockers` (deduped), and keep `missing_powers = []` so `Save as Draft` remains actionable!
  - **For all other actions:** collect every `required_power_for_action(a)` not currently held by `caller` on `proposal.org_id` into sorted `missing_powers`.
- **Mid-flight `403` on `POST /api/messaging/assistant/proposals/{proposal_id}/decisions`:**
  - When Core rejects pre-TX with `403 permission_denied` (`receipt is None`, e.g., power was revoked between card render and tap), Core calls AI Engine `POST /v1/proposals/{id}/finalize-decision` with **`revert_to_pending=True`** (NOT terminal `failed`!) so the card unlocks back to `pending_approval` (preserving inspectability and letting the user dismiss it via `Cancel`, or see `missing_powers` on re-fetch).

### 5.4 `GET /api/messaging/groups/{conversation_id}` (`GroupDetailResponse`, `CAMS/app/schemas/messaging.py:114`)
Add additive boolean field:
- `can_manage_assistant: bool`:
  - `True` when caller is an active Messaging human member of the group AND (`caller_role == "manager"` OR (`group.org_id is not None` AND `PermissionService.can(session, caller, "group_assistant.manage", org_id=group.org_id)`)).
  - `False` otherwise.
- `caller_role` (`"member" | "manager"`) remains untouched and continues governing Messaging group administration (invites, member roles, group deletion).

---

## 6. Updates to `AI -> Core` Endpoints (`/ai-tools/v2/*`)

1. **`GET /ai-tools/v2/users/{user_id}/context` (`CAMS/app/api/endpoints/ai_tools_v2.py:65-81`):**
   - **Security hardening (V3-M1a):** `X-Campusly-Actor-Id` is now **mandatory** (`require_actor_id`) and MUST equal `user_id` (`400 actor_required` if absent; `403 permission_denied` on mismatch). AI Engine already sends `actor_id=dm.user_id`.
   - **Coordinated schema rollout (V3-M1b / paired AI Engine compatibility):** Widen `OrganizerOrgContextOut.role` to `Literal["PRESIDENT", "MEMBER", "ADMIN"]` and add `display_title: Optional[str] = None`. Because AI Engine's V2 `OrganizerOrgContext` enforces `extra="forbid"`, deploy AI Engine's DTO widening before Core serializes `display_title` or `role="MEMBER"` on this route.
2. **`GET /ai-tools/v2/students/search` (`CAMS/app/api/endpoints/ai_tools_v2.py:248-270`):**
   - Requires `personal_assistant.use` **AND** holding at least one of `{"volunteer.manage", "registration.review"}` in at least one authorized org (`403 permission_denied` otherwise).
   - **H5 parity (`GET /api/students/search`, `volunteer.py:52-73`):** In V3-M1b, tighten H5 `GET /api/students/search` from auth-only to require at least one of `volunteer.manage`, `registration.review`, or `can_manage_org_members` (covering real Presidents adding org members / acting presidents as well as Volunteer/Review managers, while closing arbitrary student directory scraping by unpowered students or `activity.create`-only drafters).
3. **`POST /ai-tools/v2/proposals/validate` & `POST /api/messaging/assistant/proposals/{id}/decisions`:**
   - Replace `execute_approved_proposal`'s private `_resolve_user_org_powers` call (`personal_assistant_executor.py:1646`) with public `PermissionService.can(pre_session, caller, POWER_PERSONAL_ASSISTANT_USE, org_id=org_id)` while preserving per-action `PermissionService.can` checks inside the single transaction (`:1731-1743`).
4. **`POST /ai-tools/v1/agents/{agent_sub}/credential` (`pa-<user_id>`):**
   - Already calls `PermissionService.can(session, user, POWER_PERSONAL_ASSISTANT_USE)` (`ai_tools_service.py:372-377`). Automatically supports powered `MEMBER`s once V3-M1a refactors `PermissionService`, and returns `403 permission_denied` the instant the member's last grant expires or is revoked.
   - **Honest revocation behavior:** When `pa-<user_id>` credential minting returns `403`, AI Engine cannot send a Messaging reply without a valid agent token — it invalidates the cached token and stops cleanly (if a cached token is still briefly valid during the turn, `_send_revoked_reply` posts the `"Access inactive"` notice). `cams-h5` hides/locks the Personal Assistant entry immediately on `POST /personal-dm` (`eligible: false`) or `403` on `GET /proposals/{id}`.

---

## 7. Exact H5 REST Route Alignment Matrix (`V3-M1b` in `CAMS`)

All real paths verified verbatim against `CAMS/app/api/routes.py` and endpoint modules:

| Real Route Path & Anchor | Current Auth Check | V3-M1b `PermissionService` Rule | `reviewer_emails` Coexistence |
| --- | --- | --- | --- |
| `GET /api/activities` (`activities.py:107-130`) | **None** (leaks `DRAFT` if `?status=DRAFT` passed!) | Public statuses (`PUBLISHED`, `ACTIVE`, `COMPLETED`) remain open to all authenticated users (preserving `tests/test_activity_org_name.py`). Requesting any non-public status (`DRAFT`, `CANCELLED`, `ARCHIVED`) requires `org_id` (unless `ADMIN`) + `activity.read_internal` on `org_id` (`403` otherwise) | None |
| `GET /api/activities/{activity_id}` (`activities.py:479-501`) | **None** (leaks `DRAFT` details & `reviewer_emails`!) | Public statuses remain readable by authenticated users. Non-public statuses (`DRAFT`, `CANCELLED`, `ARCHIVED`) require `activity.read_internal` on `resource=activity` (`403` otherwise). Redact `reviewer_emails` from public response unless caller holds `activity.read_internal` or `registration.read` | None |
| `POST /api/activities` (`activities.py:147`) | `verify_create_permission` (PRESIDENT) | `activity.create` on `org_id=request.org_id` | None |
| `PATCH /api/activities/{activity_id}` (`activities.py:175`) | Already `PermissionService` (`activity.edit`) | Keep `activity.edit` on `resource=activity` | None |
| `POST/PATCH/DELETE /api/activities/{activity_id}/sessions*` (`activities.py:257,302,344`) | `verify_modification_permission` (PRESIDENT) | `activity.edit` on `resource=activity` | None |
| `PATCH /api/activities/{activity_id}/reviewers` (`:421`), `/registration-close` (`:1353`), `/registration-settings` (`:1453`) | `verify_modification_permission` (PRESIDENT) | `activity.edit` on `resource=activity` | None |
| `PATCH /api/activities/{activity_id}/publish` (`activities.py:460`) | `verify_modification_permission` (PRESIDENT) | `activity.publish` on `resource=activity` | None |
| `GET /api/activities/{activity_id}/registrations` (`activities.py:987`) | `verify_review_permission` (PRESIDENT or reviewer) | `registration.read` on `resource=activity` **OR** `user.email in activity.reviewer_emails` | **Additive union** |
| `POST /api/activities/{activity_id}/registrations/{registration_id}/review` (`activities.py:1015`) | `verify_review_permission` (PRESIDENT or reviewer) | `registration.review` on `resource=activity` **OR** `user.email in activity.reviewer_emails` | **Additive union** |
| `GET /api/activities/{activity_id}/students/{student_id}/progress` (`activities.py:1177-1205`) | `verify_modification_permission` (PRESIDENT) | `attendance.read_stats` on `resource=activity` | None |
| `POST /api/activities/{activity_id}/check-eligibility` (`activities.py:1402-1430`) | Auth bypass on `REGISTERED` (`verify_modification_permission` only called on `WALK_IN`!) | Close bypass: ALL entry modes require `attendance.read_stats` **OR** `activity.edit` on `resource=activity` | None |
| `POST/GET /api/attendance/sessions/{session_id}/windows`, `GET/DELETE /api/attendance/windows/{window_id}`, `POST /api/attendance/windows/{window_id}/{activate,deactivate,extend}` (`attendance.py:45-249`) | `get_session_for_president` / `get_window_for_president` (PRESIDENT or reviewer) | `attendance.manage` on `resource=activity` **OR** `user.email in activity.reviewer_emails` *(note: `GET .../windows` also accepts `attendance.read_stats` so read-only stats viewers can view windows)* | **Additive union** |
| `GET /api/attendance/activities/{activity_id}/windows/{window_id}/stats`, `GET /api/attendance/activities/{activity_id}/sessions/{session_id}/stats` (`attendance.py:252-311`) | `get_*_with_activity_verification` (PRESIDENT only) | `attendance.read_stats` on `resource=activity` | None (unchanged) |
| `GET /api/students/search` (`volunteer.py:52-73`) | Auth-only (`get_current_user`) | Require `volunteer.manage`, `registration.review`, or `can_manage_org_members` in `>= 1` active org (or `ADMIN`) | None |
| `POST/GET/DELETE /api/sessions/{session_id}/volunteers*`, `GET /api/sessions/{session_id}/volunteers/stats` (`volunteer.py:78-174`) | `get_session_for_president` (PRESIDENT or reviewer) | `volunteer.manage` on `resource=activity` **OR** `user.email in activity.reviewer_emails` *(reads also accept `attendance.read_stats`)* | **Additive union** |
| `GET /api/activities/{activity_id}/volunteers/summary` (`volunteer.py:181-207`) | `verify_modification_permission` (PRESIDENT) | `volunteer.manage` **OR** `attendance.read_stats` on `resource=activity` | None |
| `GET /api/organizations/{org_id}/students/{student_id}/activities` (`student.py:41-93`, called by `president-student-lookup.vue`) | `require_president_of_org` | `attendance.read_stats` on `org_id` | None |
| `GET /api/organizations/{org_id}/acting-president` (`organizations.py:96-108`) | `require_president_of_org` | `require_org_team_viewer(org_id)` (Real President, Acting President, or org-owning Admin) | None |
| `POST /api/messaging/groups` (`messaging.py:153-172`, `messaging_service.py:598-644`) when `org_id`/`activity_ids`/`enable_assistant` set | `resolve_and_authorize_org_activities` (PRESIDENT/ADMIN/creator) | Authorize `group_assistant.manage` on `org_id` (plus `Organization.is_active == True`) **OR** activity creator | None |
| `GET /api/messaging/assistant/eligible-activities` (`messaging.py:321`, `ai_assistant_service.py:462-514`) | Direct PRESIDENT query (no group param; missed `ADMIN`) | Activities in active orgs where caller holds `group_assistant.manage` **OR** `Activity.created_by == caller.id` (no group membership required) | None |
| `GET /api/messaging/activities/{activity_id}/groups` (`messaging.py:406`, `ai_assistant_service.py:516-544`) | Non-public gated on creator or `is_active_org_president` | Non-public gated on `activity.read_internal` on `resource=activity` **OR** creator (group list still filtered by Messaging membership) | None |
| `POST /api/messaging/groups/{cid}/assistant/enable`, `POST/DELETE .../activities*` (`messaging.py:416-464`, `ai_assistant_service.py:648-981`) | Messaging `manager` + PRESIDENT / creator | Active Messaging group membership + `group_assistant.manage` on `org_id` **OR** Messaging `manager` + activity creator | None |
| **V1 Leader Panel proxy (8 manager-gated routes)** (`messaging.py:514-685`, `ai_assistant_service.py:1464-1545`) | Live Messaging `manager` role only | Live Messaging group membership **AND** (`caller_role == "manager"` **OR** (`group.org_id` and `group_assistant.manage` on `group.org_id`)) | None |
| `GET /api/messaging/assistant/led-groups` & `POST /api/messaging/assistant/draft-reply` (`messaging.py:330-351`, `ai_assistant_service.py:1675-1972`) | Live Messaging `role == "manager"` only | Active assistant-enabled groups where caller is a Messaging member AND (`caller_role == "manager"` **OR** (`group.org_id` and `group_assistant.manage` on `group.org_id`)) | None |
| **Out of V3-M1 scope (remain President-only until V3-M3):** `blocks.py` (`block.manage`), `special_checks.py` (`special_check.manage`), `PUT/DELETE /organizations/{org_id}/acting-president*` (`require_real_president_of_org`), `member_invite` create/revoke, `cancel_registration` | Existing `PRESIDENT` / `require_real_president_of_org` / `verify_modification_permission` | Unchanged in V3-M1 (migrated cleanly in V3-M3) | None |

---

## 8. Conformance & Verification Checklist (`V3-M1a` + `V3-M1b`)

- **V3-M1a (`CAMS` real PostgreSQL):**
  1. Migration upgrade from `f3a9c2e4b718` converts existing active `VICE_PRESIDENT` rows to `MEMBER` (`display_title="Vice President"`, `0` powers) cleanly; existing multi-president tests (`test_shared_priority.py`, `factories.py`) continue passing.
  2. Real `PRESIDENT` (and org-owning `ADMIN`) can add/remove members, set `display_title`, replace powers via preset or custom list, and view audit entries; `Acting President` and `MEMBER` receive `403` on all member/power mutations (`GET /members`, `GET /power-audit`, `GET /acting-president` allowed read-only for Acting President and org-owning Admin).
  3. Concurrent `POST /members`, `PUT /powers`, `DELETE /members`, and `PUT /acting-president` barrier tests pass with zero unhandled DB unique errors and zero reactivatable orphan grants.
  4. Expired grants (`expires_at <= now`) are ignored immediately by `PermissionService` with zero background sweep, and re-granting an expired power via `PUT /powers` cleanly revokes the expired row (`revoke_reason="expired"`) before inserting the fresh row.
  5. Removing an active `Acting President` via `DELETE /members` returns `409 acting_president_active`; removing a normal member atomically revokes all active power grants.
  6. Member with `0` powers has `personal_assistant.use == False`; granting `attendance.manage` yields alphabetically sorted `["activity.read_internal", "attendance.manage", "attendance.read_stats", "personal_assistant.use"]`; revoking it immediately revokes `personal_assistant.use` and `pa-<user_id>` credential minting returns `403`.
  7. `GET /api/auth/me` filters out inactive orgs and exposes `display_title`, `powers`, `can_manage_members` accurately (deduping dual `MEMBER` + `Acting President`).
  8. `GET /ai-tools/v2/users/{user_id}/context` rejects missing/mismatched `X-Campusly-Actor-Id` (`400`/`403`), and all new `/api/organizations/*` endpoints return `Cache-Control: no-store` (including `4xx`).
- **V3-M1b (Cross-Repo):**
  9. **Activity Drafter** (`activity.create` + `activity.edit`, no `activity.publish`) drafts an activity in Personal DM → receives `Save as Draft`-only card (`publish_blockers` cites missing `activity.publish`) → approves draft → opens draft in `cams-h5` without `403` bounce (attendance sections skipped cleanly) → cannot publish (`403`).
  10. **Event Ops** (`attendance.manage` + `registration.read` + `volunteer.manage`) runs attendance reports & assigns volunteers in Personal DM, opens Attendance Roster & Session Stats in `cams-h5` without `403`, and gets cleanly refused when asking to create/edit/publish an activity.
  11. **Mid-flight revocation:** member drafts a publish/window proposal → President revokes the required power (keeping another power) → `GET /proposals/{id}` returns `missing_powers` (or strips `"publish"` + sets `preferred_variant="draft"` for `create_activity_bundle` when `activity.create` remains) → tapping Approve returns `403 permission_denied` and reverts proposal to `pending_approval` so user can Cancel cleanly.
  12. **Group Assistant Core-authoritative access:** member with `group_assistant.manage` (not a Messaging `manager`) joins an org activity group → `GET /messaging/groups/{cid}` returns `can_manage_assistant: true` → sees populated Leader Panel (`knowledge`, `escalations`, `settings`, `linked activities`) and can use DM `Draft reply` → President revokes `group_assistant.manage` → immediately receives `403` with zero Messaging calls.
  13. **Draft & eligibility security fixes:** unprivileged student gets `403` on `GET /api/activities?status=DRAFT`, `GET /api/activities/{draft_id}`, and `POST /api/activities/{id}/check-eligibility` (both `REGISTERED` and `WALK_IN`), while public `GET /api/activities?org_id=...` continues working.
  14. **`reviewer_emails` additive union:** external non-member reviewer continues reviewing applications and managing windows without gaining org-wide powers or Personal Assistant DM.
