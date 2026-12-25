# V3 Architectural Decisions: Org Members, Dynamic Power Grants & Scoped Personal Assistant • 25 December 2026

Accepted for **V3-M0** contract freeze across `Campusly-Core` (`CAMS`), `campusly-ai-engine`, and `cams-h5` (with zero changes to frozen `campusly-messaging-engine` Schema v6 / F8 and zero schema changes to `campusly-ai-engine`). Extends [Founding decisions](foundation.md), [M2 decisions](m2-leader-panel.md), [M3a decisions](m3a-core-integration.md), [M4a decisions](m4a-draft-recheck-hardening.md), and [V2 decisions](v2-personal-assistant.md).

**1. 2-tier organization model (`PRESIDENT` + Org `MEMBER`), retiring `VICE_PRESIDENT` as a permission rank.**
- Student clubs use wildly different titles (VP, Secretary, Tech Lead, Media Lead, Logistics). Hardcoding fixed intermediate ranks creates rigid permission buckets that never match real clubs.
- Canonical org roles are `PRESIDENT` (one real head per org, plus optional `is_acting=True` deputies) and `MEMBER` (with an optional purely cosmetic `display_title` string that carries zero authorization semantics). Future top-level university governance (e.g., Faculty Advisor) can slot cleanly above `PRESIDENT`.
- Existing active `VICE_PRESIDENT` rows in `CAMS` are explicitly migrated to `MEMBER` with `display_title = COALESCE(display_title, 'Vice President')` and `0` initial operational powers (fail-closed; matching V2's zero-power status for `VICE_PRESIDENT`). The PostgreSQL `orgrole` enum value stays harmlessly in place to avoid destructive enum DDL.

**2. Single-root governance: Real `PRESIDENT` only manages Org Members and Power Grants.**
- Acting Presidents automatically inherit all current and future **operational** org powers (`activity.*`, `attendance.*`, `volunteer.*`, `registration.*`, `group_assistant.manage`), and may view the Org Team roster and power audit log read-only.
- Only the **real `PRESIDENT`** (plus the org-owning platform `ADMIN`) may add/remove Org Members, edit cosmetic titles, grant/revoke Power Grants, or appoint/revoke Acting Presidents. This eliminates delegation-cascade risk and prevents compromised deputies from reshaping organization access.

**3. Atomic `organization_power_grants` table + central `POWER_CATALOG` + UX Presets (fail-closed on future powers).**
- Operational grants live in a dedicated `organization_power_grants` table (separate from `organization_roles`) with `granted_by`, `granted_at`, optional `expires_at` (enforced immediately at query time in `PermissionService`, never relying on a background sweep), `revoked_by`, `revoked_at`, and `revoke_reason`.
- Keeping `organization_roles` separate preserves a member's underlying `MEMBER` row and grants across temporary Acting President promotions/revocations, while removing a `MEMBER` atomically revokes all active grants in one transaction (and `PermissionService` always joins active org membership).
- New future features only add an entry to Core's `POWER_CATALOG` — zero DB migrations. New powers are automatically inherited by `PRESIDENT` / `Acting President` and **never** automatically granted to existing `MEMBER`s (fail-closed).
- Only actively enforced powers appear in the live `POWER_CATALOG` (zero dead toggles); UI presents 4 plain-English Presets (`Event Ops`, `Applications Reviewer`, `Activity Drafter`, `Event Manager`) with an optional expandable per-power drawer.

**4. Full `PermissionService` (`C6 v3`) refactor + derived `personal_assistant.use` + H5 REST route alignment.**
- V2's `PermissionService.can()` validated against a hardcoded `_ALL_V2_POWERS_SET` and bypassed `_resolve_user_org_powers()` with a president-only special case for `personal_assistant.use`. V3 refactors `can()`, `require()`, `_resolve_user_org_powers()`, `list_authorized_organizations()`, and widens `AuthorizedOrgContext.role` to `"PRESIDENT" | "MEMBER" | "ADMIN"`.
- `personal_assistant.use` is **derived dynamically** (never stored in `organization_power_grants`): active `ADMIN`, or active `PRESIDENT`/`Acting President`, or active `MEMBER` with `>= 1` non-revoked, non-expired operational grant in an active org. Revoking a member's last grant immediately revokes Personal Assistant eligibility and `pa-<user_id>` credential minting.
- Existing V2-covered H5 REST routes (`activities`, `sessions`, `attendance`, `volunteers`, `registrations review`) migrate onto `PermissionService` in V3-M1b so H5 deep-links and AI V2 never disagree.

**5. Additive-union coexistence with per-activity `reviewer_emails` (org-scoped grants first).**
- Power grants in V3-M1 are strictly **org-scoped** (`org_id + student_id + power`), avoiding per-activity RBAC complexity.
- Application review and attendance window endpoints accept `PermissionService.can(...)` **OR** `user.email in activity.reviewer_emails`. External guest reviewers keep working per-activity without gaining org membership, org-wide stats, or Personal Assistant access.

**6. Core as single source of truth for Group Assistant Leader Panel — zero Messaging role mirroring.**
- Mirroring Core org powers into Messaging `manager` roles creates two-way sync and revocation drift.
- Instead, Core authorizes Group Assistant Leader Panel proxy routes and enable/link/unlink via live Messaging membership **AND** (`caller_role == "manager"` **OR** Core `group_assistant.manage` on `group.org_id`), exposing additive `can_manage_assistant: bool` on `GET /api/messaging/groups/{conversation_id}`. Revoking `group_assistant.manage` in Core takes effect immediately with zero Messaging mutations.

**7. Explicit two-phase delivery (`V3-M1a` → `V3-M1b`) and deterministic AI Engine power scoping.**
- `V3-M1a` ships the thin Core foundation first (migration, `POWER_CATALOG`, refactored `PermissionService`, Org Members & Powers CRUD + audit, `/api/auth/me` & `/ai-tools/v2/users/{id}/context` updates).
- `V3-M1b` ships deterministic per-power tool/action gating in `campusly-ai-engine` (zero AI DB migration), H5 REST route alignment + `can_manage_assistant` + `missing_powers` in `CAMS`, and `cams-h5` `Org Team` UI + power-aware `getManageableOrgRoles()` / Personal Assistant chips.
- Track 2 Slice 2 (Application Triage Copilot + Personal↔Group Bridge), Slice 3 (Live Event-Day Ops + contextual `✦ Ask Assistant`), and Slice 4 (Team Mode UI revival from `origin/feature/team-registration` + full 10+ gate audit) follow cleanly on top of this foundation.
