# Organization Members, Dynamic Power Grants & Scoped Personal Assistant — Design (AI Engine v3, Phase 1)

**Date:** 25 December 2026
**Status:** Frozen for **V3-M0** contract baseline (extends V2 [Personal Assistant Design](2026-12-23-personal-assistant-v2-design.md) and V1 [Group Assistant Design](2026-12-13-group-assistant-design.md))
**Base branch:** `development` (`v2-verified` merged at `ec0314f`)
**Companion contracts & guides:**
- [Core Org Members, Dynamic Powers & V3 Auth Contract](../contracts/core-org-powers-v3.md)
- [Core AI-Tools & Personal Assistant V2 Contract](../contracts/core-ai-tools-v2.md) (baseline extended additively by V3)
- [AI Engine HTTP API & Messaging Metadata Contract](../contracts/engine-api.md) (Section 5.7 — V3 Scoped Personal Assistant & Role Widening)
- [V3 Architectural Decisions (ADR)](../decisions/v3-org-members-and-powers.md)
- [Parallel Frontend Implementation Guide (`cams-h5`)](../guides/frontend-v3-org-team-and-scoped-assistant-guide.md)
- [Post-V2 Brainstorm & Track 2 Roadmap](2026-12-25-post-v2-brainstorm.md)

---

## 1. Intent and Product Thesis

**V1** automated group Q&A and leader knowledge extraction. **V2** gave solo organization **Presidents** and **Acting Presidents** a private Personal Assistant DM to create, clone, edit, publish, and run event-day attendance/volunteers.

In real university clubs, however, the President does not run every event alone. Clubs have volunteers, event coordinators, application reviewers, and media/tech leads — and **every club uses different titles and structures**. Hardcoding fixed ranks like `VICE_PRESIDENT` or `OFFICER` creates rigid buckets that never fit real organizations, while making every helper an Acting President hands out unrestricted org-wide authority.

**V3 Phase 1 (V3-M1a + V3-M1b)** solves organizational delegation cleanly once and for all:
1. **Simple 2-tier org hierarchy:** Every organization has one head (**`PRESIDENT`**, plus optional temporary **Acting Presidents**) and **Org `MEMBER`s** (with optional purely cosmetic `display_title` labels like `"Media Lead"`, `"Event Ops"`, or `"Vice President"`). If university governance ever requires a higher tier later (e.g., Faculty Advisor / Student Affairs), it slots cleanly above `PRESIDENT`.
2. **Dynamic, future-proof capability grants (`POWER_CATALOG`):** The real President adds/removes Org Members and grants them configurable operational powers (presented as 4 plain-English UX Presets with expandable per-power customization). Whenever Campusly ships a new organizer feature in V3-M2/M3/M4 or beyond, Core registers a new power ID in `POWER_CATALOG` with **zero schema migrations**, and Presidents can immediately delegate it to any member.
3. **Zero auth drift across H5, V2 Personal Assistant, and V1 Group Assistant:** Every delegated power is enforced through one refactored Core `PermissionService` (`C6 v3`) across H5 REST endpoints, V2 Personal Assistant tools/proposals, and V1 Group Assistant Leader Panel access — with **zero** changes to frozen `campusly-messaging-engine` Schema v6 (`f8-verified`).
4. **Scoped Personal Assistant for powered members:** Regular `MEMBER`s with `0` powers remain standard club members (receiving existing Member Invite Priority, with no Personal Assistant DM). Any `MEMBER` holding `≥ 1` active operational power automatically unlocks their own private **Scoped Personal Assistant DM**, where tools, dry-run validation, prompts, and starter chips strictly match their exact granted powers.

---

## 2. Scope, Non-Goals, and Anti-Goals

### 2.1 In Scope for V3 Phase 1 (`V3-M1a` + `V3-M1b`)

1. **Core Org Membership & Dynamic Power Grants (`V3-M1a` — `CAMS` foundation):**
   - Append-only Alembic migration off `f3a9c2e4b718`:
     - Add optional cosmetic `display_title VARCHAR(64)` to `organization_roles`.
     - Explicit, fail-closed data migration for legacy `VICE_PRESIDENT` rows → `MEMBER` (`display_title = COALESCE(display_title, 'Vice President')`, `0` initial operational powers; PostgreSQL `orgrole` enum value preserved harmlessly for backward compatibility).
     - Add partial unique index `uq_org_roles_active_student_role` on `organization_roles` preventing duplicate active `(org_id, student_id, role, is_acting)` rows (single-real-president unique index intentionally deferred to preserve `admin_service.assign_president` and existing multi-president regression fixtures).
     - Create `organization_power_grants` table with `org_id`, `student_id`, `power`, `granted_by`, `granted_at`, `expires_at`, `revoked_by`, `revoked_at`, `revoke_reason`, and active partial unique index (serialized via per-member advisory lock + `FOR UPDATE`).
   - Central Core `POWER_CATALOG` (10 live V3-M1 operational powers + implied dependency closure + 4 UX Presets + reserved future power IDs for V3-M2/M3/M4).
   - Complete refactor of `PermissionService` (`C6 v3`): `can()`, `require()`, `_resolve_user_org_powers()`, `list_authorized_organizations()`, `can_view_org_team()`, `can_manage_org_members()`, and `AuthorizedOrgContext.role: Literal["PRESIDENT", "MEMBER", "ADMIN"]`.
   - Real-President-only (+ org-owning Admin) Org Member & Power Grant CRUD + grant audit history endpoints (`/api/organizations/{org_id}/members*`, `/api/organizations/{org_id}/power-audit`, `/api/organizations/power-catalog`) with `Cache-Control: no-store`.
   - Additive `/api/auth/me` extension (`MeOrganizationRole` adds `display_title`, `powers`, `can_manage_members`; filters inactive orgs) so `cams-h5` recognizes powered `MEMBER`s.
   - Hardened `GET /ai-tools/v2/users/{user_id}/context` requiring `X-Campusly-Actor-Id` (with coordinated V3-M1b rollout of `display_title` / `role="MEMBER"` so strict `extra="forbid"` AI Engine never breaks mid-deploy).

2. **Scoped Personal Assistant, Core-Authoritative Group Assistant & H5 Org Team UI (`V3-M1b` — `CAMS` + `campusly-ai-engine` + `cams-h5`):**
   - **Core H5 REST route alignment:** Migrate existing V2-covered organizer routes (`activities`, `sessions`, `attendance`, `volunteers`, `registrations review`) and V1 Group Assistant Leader Panel proxy / enablement routes onto `PermissionService`, establishing explicit additive-union coexistence with `reviewer_emails`.
   - **Core-authoritative Group Assistant access (zero Messaging role sync):** Authorize Group Assistant Leader Panel and enable/link/unlink via Core `group_assistant.manage` OR Messaging group `manager`, exposing additive `can_manage_assistant: bool` on `GET /api/messaging/groups/{conversation_id}`.
   - **Proposal revocation visibility:** Add additive `missing_powers: list[str]` to `GET /api/messaging/assistant/proposals/{proposal_id}` so H5 immediately disables stale pending approval buttons when a member's specific power is revoked while keeping other powers.
   - **AI Engine (`campusly-ai-engine`, zero DB migration):** Widen `OrganizerOrgContext.role`, add deterministic per-power tool gating in `_ScopedPersonalTools` and pre-validation action checks in `personal_dm_run.py`, tighten `search_students` access, and update system prompts for scoped organizers (e.g., Activity Drafters without `activity.publish` draft cleanly and never promise publishing).
   - **Frontend (`cams-h5`):**
     - Replace president-only `getActivePresidentRole()` gating with power-aware `getManageableOrgRoles()` across `me.vue` (immediately syncing `president-shortcut.service.ts` for `home.vue`), `use-president-org.ts` (avoiding 403 bounces on optional sections), and President screens (skipping unauthorized API fetches, hiding unauthorized controls cleanly, and supporting multi-org switching).
     - Ship the **`Org Team`** management page (registered in both `APP_ROUTES` and `PROTECTED_ROUTES`; real President only: Members + Presets/Custom Powers + Acting Presidents + visible Grant Audit History).
     - Update Personal Assistant DM (`chat.models.ts`, `chat.repository.api.ts`, `room.vue`, `personal-proposal-card.vue`) to remove hardcoded `'PRESIDENT' as const`, render power-aware starter chips, and show clear `Permission removed` card state (keeping `Cancel` enabled) when `missing_powers` is non-empty.
     - Update `chat.repository.api.ts` and `group-info.vue` to gate both Assistant data fetching and the `Assistant` tab / enable / link controls on `isLeader || canManageAssistant` while keeping Messaging group admin actions on `isLeader`.

### 2.2 Explicit Non-Goals for V3-M1 (Planned for Later V3 Slices)

- **Conversational Org Member / Power delegation in Personal DM** (`add_org_member`, `update_org_member_powers` AI proposals) — deferred until after V3-M1a/M1b CRUD + audit trail are proven in UI.
- **Acting President `expires_at`** — `OrganizationRole` currently has no `expires_at` column or sweep; expiry in V3-M1 applies to `organization_power_grants` only.
- **Per-activity power grants** — V3-M1 grants are strictly **org-scoped** (`org_id + student_id + power`). Per-activity external guest access stays on `reviewer_emails`.
- **Track 2 Slice 2 (`V3-M2`):** Application Triage Copilot (Core atomic batch review endpoint + `<untrusted>` answer framing + capped batches) and Personal ↔ Group Bridge (`post_group_notice` + unified escalation/conflict inbox in DM).
- **Track 2 Slice 3 (`V3-M3`):** Live Event-Day Ops (`mark_attendance_manual`, Special Checks via chat, signed CSV export, No-Show/Blocks, `cancel_activity`/`complete_activity`, contextual `✦ Ask Assistant` buttons, parallel DM prefetch, CJK time parser).
- **Track 2 Slice 4 (`V3-M4`):** Team Mode UI revival (clean port of 13 commits from `cams-h5` `origin/feature/team-registration`) + full 10+ gate audit in `personal_assistant_executor.py` + AI team tools/actions.
- **Explicitly excluded by owner:** Stamp rules, Certificates, heavy multi-pod scaling infrastructure, and any changes to frozen `campusly-messaging-engine` Schema v6.

### 2.3 Anti-Goals (Failure Even If It "Works")

- **Delegation cascade:** An Acting President or delegated Member MUST NEVER be able to add/remove Org Members, modify power grants, or appoint/revoke Acting Presidents. Governance stays strictly single-root (**real `PRESIDENT` only**).
- **Silent privilege elevation on migration or future features:** Legacy `VICE_PRESIDENT` rows MUST migrate with `0` initial powers, and newly added powers in future releases MUST default to `PRESIDENT` / `Acting President` only — never auto-granted to existing regular `MEMBER`s.
- **Orphaned power grants:** Removing a student's `MEMBER` role MUST atomically revoke all their power grants AND `PermissionService` MUST always join active org membership, so no stale row can ever leak access.
- **H5 vs. AI auth mismatch:** A member allowed to run an action via Personal Assistant MUST NOT hit a `403` when tapping `Open Activity` to inspect/manage that same capability in `cams-h5`.
- **Messaging role sync drift:** Core MUST NOT mirror `group_assistant.manage` into Messaging `manager` roles; Core `PermissionService` is the single live source of truth.
- **Dead toggles:** Every power exposed in the live `POWER_CATALOG` MUST be enforced in Core right now (future V3-M2/M3/M4 powers are reserved in spec only until their slices ship).

---

## 3. Organization Hierarchy & Governance Model

```text
[Optional Future Top Tier: Faculty Advisor / University Governance]   (slots cleanly above PRESIDENT)
         │
         ▼
  Real PRESIDENT (at most 1 active per org: role=PRESIDENT, is_acting=FALSE)
    ├── Automatically inherits ALL current & future operational powers
    ├── SOLE org-level governance authority:
    │     • Appoint / revoke Acting Presidents
    │     • Add / remove Org Members & edit cosmetic display_title
    │     • Grant / replace / revoke Member Power Grants (+ view audit history)
         │
         ├── Acting President (role=PRESIDENT, is_acting=TRUE; 0..N per org)
         │     • Automatically inherits ALL current & future operational powers
         │     • Can view Org Team & Acting President list (read-only)
         │     • CANNOT add/remove members, edit power grants, or manage Acting Presidents
         │
         └── Org MEMBER (role=MEMBER, is_acting=FALSE; optional cosmetic `display_title`)
               • Cosmetic `display_title` has ZERO authorization semantics
               • Automatically qualifies for Member Invite Priority (`check_org_membership`)
               • Holds 0..N explicit rows in `organization_power_grants` (optional `expires_at`)
               • 0 active operational powers  → regular member (no Personal Assistant DM, no Manage tab)
               • ≥1 active operational powers → unlocks Scoped Personal Assistant DM + Scoped Manage UI
```

### Key State-Transition Invariants

1. **Promoting an existing `MEMBER` to Acting President:** Leaves the student's `MEMBER` row and `organization_power_grants` untouched. While Acting President is active, `PermissionService` resolves them as `role="PRESIDENT", is_acting=True, powers=ALL_OPERATIONAL_POWERS`. When Acting President is revoked, they cleanly fall back to their `MEMBER` role and remaining valid grants.
2. **Removing a `MEMBER` (`DELETE /api/organizations/{org_id}/members/{student_id}`):**
   - Rejects removing the real `PRESIDENT` (`400 cannot_remove_president`).
   - Rejects removing a student who is currently an active `Acting President` (`409 acting_president_active`, instructing the real President to revoke acting status first).
   - Otherwise, in **one PostgreSQL transaction**, sets `organization_roles.is_active = FALSE, deactivated_at = now()` and revokes all active `organization_power_grants` for `(org_id, student_id)` (`revoked_at = now(), revoked_by = caller.id, revoke_reason = "member_removed"`).
3. **Instant query-time `expires_at` enforcement:** Every `PermissionService` query filters `revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())`. Authorization NEVER relies on a background sweeper to enforce expiry.
4. **Admin scope note:** Platform `ADMIN` continues holding operational powers across active organizations per V2 `PermissionService`; org-level admin endpoints (`/api/admin/organizations/*`) remain governed by `get_org_for_admin` (`org.created_by == admin.id`). For `/api/organizations/{org_id}/members*`, real `PRESIDENT` of `org_id` is authorized (and platform `ADMIN` who created the org may inspect/administer if needed — explicitly documented in [Core Org Powers Contract §4](../contracts/core-org-powers-v3.md)).

---

## 4. Central `POWER_CATALOG`, Dependencies & UX Presets

### 4.1 Live V3-M1 Operational Powers (10 Atomic Powers)

Stored in Core's single source of truth (`app/services/power_catalog.py`) and returned dynamically by `GET /api/organizations/power-catalog`:

| Power ID | Category | Implies (Transitive Closure) | Human Label | Enforced In |
| --- | --- | --- | --- | --- |
| `activity.read_internal` | Activities | *(none)* | View internal activities & drafts | Core `/ai-tools/v2/` activity list/detail + H5 Manage Activity list/detail |
| `activity.create` | Activities | `activity.read_internal` | Create draft activities *(session edits require `activity.edit`; `activity_drafter` grants both)* | `POST /api/activities`, V2 `create_activity_bundle` (`draft`) |
| `activity.edit` | Activities | `activity.read_internal` | Edit activities & manage sessions | `PATCH /api/activities/{id}`, session CRUD, registration settings, V2 `update_activity` / `*_session` |
| `activity.publish` | Activities | `activity.read_internal` | Publish activities | `PATCH /api/activities/{id}/publish`, V2 `publish_activity` & `create_activity_bundle` (`publish`) |
| `attendance.read_stats` | Attendance | `activity.read_internal` | View attendance reports & stats | Window/session stats, roster progress, V2 attendance reports |
| `attendance.manage` | Attendance | `attendance.read_stats`, `activity.read_internal` | Manage attendance windows | Window CRUD/activate/deactivate/extend, V2 `*_attendance_window` |
| `volunteer.manage` | Volunteers | `attendance.read_stats`, `activity.read_internal` | Assign & manage session volunteers | Session volunteer add/list/remove/stats, V2 `*_session_volunteer*` |
| `registration.read` | Registrations | `activity.read_internal` | View applications & participant roster | `GET /api/activities/{id}/registrations` (union with `reviewer_emails`) |
| `registration.review` | Registrations | `registration.read`, `activity.read_internal` | Approve / reject applications | `POST /api/activities/{id}/registrations/{rid}/review` (union with `reviewer_emails`) |
| `group_assistant.manage` | Group Assistant | `activity.read_internal` | Manage org group assistant & Leader Panel | Core-authoritative V1 Leader Panel proxy & enable/link/unlink (for group members) |

### 4.2 Derived Meta-Power (Never Stored in `organization_power_grants`)

- **`personal_assistant.use`:** Dynamically computed as `True` iff `user.is_active` AND (`user.user_type == ADMIN` OR `len(list_authorized_organizations(session, user)) > 0`). Impossible to leave a dangling `personal_assistant.use` grant when a member has `0` operational powers.

### 4.3 Plain-English UX Presets (Frontend & Future Chat Sugar)

Presets are pure UI/API convenience macros that expand to explicit atomic rows in `organization_power_grants` (the database never stores preset names as permission rules):

| Preset ID | Display Name | Direct Powers Granted | Effective Powers (After Implication Closure) |
| --- | --- | --- | --- |
| `event_ops` | **Event Ops** | `attendance.manage`, `registration.read`, `volunteer.manage` | `activity.read_internal`, `attendance.manage`, `attendance.read_stats`, `registration.read`, `volunteer.manage` |
| `applications_reviewer` | **Applications Reviewer** | `registration.review` | `registration.review`, `registration.read`, `activity.read_internal` |
| `activity_drafter` | **Activity Drafter** | `activity.create`, `activity.edit` | `activity.create`, `activity.edit`, `activity.read_internal` *(cannot publish)* |
| `event_manager` | **Event Manager** | `activity.create`, `activity.edit`, `activity.publish`, `attendance.manage`, `volunteer.manage`, `registration.review`, `group_assistant.manage` | All 10 live V3-M1 operational powers |

### 4.4 Reserved Future Power IDs (Not Registered in Runtime `POWER_CATALOG` Until Their Slice Ships)

- **V3-M2:** `group_notice.send` *(post approved announcements to org activity groups from Personal DM)*
- **V3-M3:** `special_check.manage`, `block.manage`, `export.read`, `activity.manage_lifecycle` *(cancel/complete)*
- **V3-M4:** `team.manage` *(create/manage team-mode activities, schedule corrections, team ops)*

Because `organization_power_grants.power` is `VARCHAR(64)` validated against `POWER_CATALOG`, activating any reserved power in a future milestone requires **zero database schema migrations**.

---

## 5. Coexistence Rules & Cross-Repo Architecture

### 5.1 `reviewer_emails` Coexistence Rule (Explicit Additive Union)

- **Registrations & Application Review (`GET .../registrations`, `POST .../review`):** Authorized if caller holds `PermissionService.can(session, user, "registration.read" | "registration.review", resource=activity)` **OR** `user.email in activity.reviewer_emails`.
- **Attendance Windows (`get_session_for_president`, `get_window_for_president`):** Authorized if caller holds `PermissionService.can(session, user, "attendance.manage", resource=activity)` **OR** `user.email in activity.reviewer_emails` *(preserves existing external trainer/reviewer workflow)*.
- **Stats & Org-Wide Access (`attendance.read_stats`, Personal Assistant DM):** Strictly `PermissionService` only — `reviewer_emails` NEVER grants org-wide powers, org membership, or Personal Assistant DM eligibility.
- **Updating `reviewer_emails` (`PATCH /api/activities/{id}/reviewers`):** Requires `activity.edit`.

### 5.2 Group Assistant Leader Panel — Core as Single Source of Truth

- Messaging group roles (`member` / `manager`) remain owned by `campusly-messaging-engine` for Messaging group administration (invites, member promotion/demotion, group deletion).
- Core NEVER writes or mirrors org powers into Messaging roles.
- Instead, for any org-bound group (`group.org_id IS NOT NULL`), Core computes `can_manage_assistant`:
  - Caller must be an active human member of that Messaging group, **AND**
  - Caller is EITHER a Messaging `manager` **OR** holds `PermissionService.can(session, caller, "group_assistant.manage", org_id=group.org_id)`.
- Core enforces this exact rule on all 8 manager-gated Leader Panel proxy routes (`PATCH /settings`, `/knowledge*`, `/escalations*`, `/conflicts*`) and returns `can_manage_assistant: bool` on `GET /api/messaging/groups/{conversation_id}` so `cams-h5` renders the `Assistant` tab identically.
- For `enable_assistant`, `link_activity`, `unlink_activity`, and `POST /api/messaging/groups` (with org/assistant): authorize when caller holds `group_assistant.manage` for `org_id` (plus active group membership for existing-group routes; real/acting Presidents and Admins inherit this automatically!) OR is the activity creator holding Messaging `manager` role. `GET /api/messaging/assistant/eligible-activities` (which takes no group ID) returns activities in active orgs where the caller holds `group_assistant.manage` OR is the creator. `GET /api/messaging/assistant/led-groups` and `POST /api/messaging/assistant/draft-reply` likewise include active org groups where the caller is a member and holds `group_assistant.manage`.

### 5.3 Scoped Personal Assistant in `campusly-ai-engine` (Zero DB Migration)

`campusly-ai-engine` already keys `personal_dms` by `user_id` (`pa-<user_id>`) and `proposals` by `(owner_user_id, org_id)`. In **V3-M1b**, AI Engine adds deterministic power scoping:
1. **Context ingestion:** `GET /ai-tools/v2/users/{user_id}/context` (now requiring `X-Campusly-Actor-Id == user_id`) returns `role: "PRESIDENT" | "MEMBER" | "ADMIN"`, `display_title`, and effective `powers[]` per org.
2. **Deterministic `_ScopedPersonalTools` guards:**
   - `list_org_activities` / `get_activity_detail` check `"activity.read_internal"` in `org_powers[org_id]`.
   - `get_activity_attendance_report` / `get_org_attendance_report` check `"attendance.read_stats"` in `org_powers[org_id]`.
   - `search_students` checks `{"volunteer.manage", "registration.review"}` intersection across authorized orgs.
   - `validate_proposal` pre-checks `required_power_for_action(action)` against `org_powers[org_id]` before calling Core (returning a crisp refusal naming the missing power), while Core remains the authoritative enforcement boundary on both dry-run and execution.
3. **Draft-only creation when lacking `activity.publish`:** An `Activity Drafter` (`activity.create` + `activity.edit`, no `activity.publish`) creates a full activity bundle; Core dry-run already emits `publish_blockers = ["Missing activity.publish permission."]` and `allowed_variants = ["draft"]` (`personal_assistant_executor.py:754-757`), so the Proposal Card naturally renders **`Save as Draft`** + **`Cancel`**!
4. **Mid-flight power revocation:**
   - If the member loses their *last* power → `personal_assistant.use` becomes `False` → Core returns `403 permission_denied` on `pa-<user_id>` credential minting, reads, and decisions → AI Engine invalidates its cached agent token and stops cleanly (sending an `"Access inactive"` notice only if a previously cached token is still briefly valid), while `cams-h5` hides/locks the Personal Assistant entry via `POST /personal-dm` (`eligible: false`) or `403` on `GET /proposals/{id}`.
   - If the member loses *one* power (e.g., `activity.publish`) while keeping another (e.g., `attendance.manage`) → `GET /api/messaging/assistant/proposals/{id}` returns additive `missing_powers` (or strips `"publish"` + sets `preferred_variant="draft"` for `create_activity_bundle` when `activity.create` remains) so H5 disables the unauthorized approval button while keeping `Cancel` actionable, and Core's execution path rejects with `403 permission_denied` and reverts the lock to `pending_approval` (`revert_to_pending=True`).

---

## 6. Phased Delivery Milestones (Track 2 Roadmap)

| Milestone | Repo(s) | Scope | Dependency |
| --- | --- | --- | --- |
| **V3-M0** *(this milestone)* | `campusly-ai-engine` (docs only) | Freeze V3 Phase 1 design spec, [core-org-powers-v3.md](../contracts/core-org-powers-v3.md), [engine-api.md §5.7](../contracts/engine-api.md), [V3 ADR](../decisions/v3-org-members-and-powers.md), [V3 H5 frontend guide](../guides/frontend-v3-org-team-and-scoped-assistant-guide.md), and roadmap | Depends on `v2-verified` (`ec0314f`) |
| **V3-M1a** *(thin Core foundation)* | `CAMS` | Append-only migration (`display_title`, legacy `VICE_PRESIDENT` migration, partial unique indexes, `organization_power_grants`), `POWER_CATALOG`, refactored `PermissionService` (`C6 v3`), real-President-only Org Members & Powers CRUD + audit endpoints, `/api/auth/me` & `/ai-tools/v2/users/{id}/context` updates + strict `X-Campusly-Actor-Id`, real-PostgreSQL & concurrency tests | Depends on **V3-M0** |
| **V3-M1b** *(Scoped AI + H5 Org Team + Route Alignment)* | `CAMS`, `campusly-ai-engine`, `cams-h5` *(H5 UI can build in parallel against V3-M0 mock guide)* | Migrate V2-covered H5 routes & V1 Group Assistant Leader Panel onto `PermissionService` (`can_manage_assistant`, `missing_powers`); deterministic per-power scoping in `campusly-ai-engine`; `cams-h5` `Org Team` page, `getManageableOrgRoles()`, power-aware Personal Assistant chips & `missing_powers` card state, `group-info.vue` `canManageAssistant`; 4-repo live E2E + `v3-m1-verified` tag | Depends on **V3-M1a** (H5 mock UI parallel off **V3-M0**) |
| **V3-M2** *(planned — separate V3-M2 contract freeze)* | `CAMS`, `campusly-ai-engine`, `cams-h5` | **Application Review Copilot** (Core atomic batch review endpoint, bounded ≤25 batches, `<untrusted>` answer wrapping, `registration.review` proposals) + **Personal ↔ Group Bridge** (`group_notice.send`, post-edit group announcement chip, unified escalation & conflict inbox in Personal DM) + conversational org-member delegation | Depends on **V3-M1b** |
| **V3-M3** *(planned)* | `CAMS`, `campusly-ai-engine`, `cams-h5` | **Live Event-Day Ops** (`mark_attendance_manual`, Special Checks via chat on H5+Android, signed CSV export, No-Show & Block triage, `cancel_activity`/`complete_activity`, server-side clone) + contextual `✦ Ask Assistant` entry points + parallel DM prefetch + CJK time parser + `executing` poll | Depends on **V3-M1b** |
| **V3-M4** *(planned)* | `cams-h5`, `CAMS`, `campusly-ai-engine` | **Team Mode Revival & AI Support** (clean port of 13 commits from `origin/feature/team-registration` onto `development` + full 10+ TEAM gate audit in `personal_assistant_executor.py` + `team.manage` tools/actions) | Depends on **V3-M1b** |

---

## 7. Recorded Owner Decisions (25 December 2026)

1. **Active track:** Track 2 (Organizer Superpowers & Delegation); Stamp rules, Certificates, and heavy multi-user scalability infra deferred.
2. **2-tier org hierarchy without `VICE_PRESIDENT`:** Real `PRESIDENT` (+ Acting Presidents) and Org `MEMBER`s with dynamic capability grants and optional cosmetic `display_title`. Future higher governance tiers slot above `PRESIDENT`.
3. **Governance default:** **Real President only** manages Org Members, Power Grants, and Acting Presidents. Acting Presidents inherit all current & future operational powers, not governance powers.
4. **Core-authoritative Group Assistant access:** No Messaging role mirroring; Core authorizes Leader Panel & group-assistant actions via `Messaging manager OR Core group_assistant.manage`.
5. **Split Slice 1 delivery:** Thin Core foundation (**V3-M1a**) first, followed by Scoped AI + H5 Org Team UI + H5 route alignment (**V3-M1b**).
6. **Zero `campusly-messaging-engine` changes:** Schema v6 (`f8-verified`) remains frozen and untouched.
