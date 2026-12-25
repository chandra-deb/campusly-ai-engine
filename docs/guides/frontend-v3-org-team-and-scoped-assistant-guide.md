# Frontend Implementation Guide: V3 Org Team, Dynamic Powers & Scoped Assistant (`cams-h5`)

**Target repository:** `cams-h5` (branch from `development`)
**Parallel development:** Can be built in parallel with `V3-M1a` (`CAMS`) and `V3-M1b` (`campusly-ai-engine` + `CAMS`) using `cams-h5`'s mock seam (`src/modules/chat/data/chat.repository.ts`) and typed client adapters, then flipped to live API for V3-M1b verification.
**Frozen contracts:**
- [V3 Org Members & Dynamic Powers Design](../specs/2026-12-25-v3-org-members-and-powers-design.md)
- [Core Org Members, Dynamic Powers & V3 Auth Contract](../contracts/core-org-powers-v3.md)
- [AI Engine HTTP API & Metadata Contract §5.7](../contracts/engine-api.md)

---

## 1. Scope & Cross-Platform Guardrails

This guide covers four tightly coordinated frontend updates in `cams-h5`:
1. **Power-aware Organizer Detection (`GET /api/auth/me`):** Replace president-only `getActivePresidentRole()` checks so delegated `MEMBER`s with `>= 1` power see the `Manage` tab, skip unauthorized API calls (zero `403` bounces!), and only see the controls/screens their `powers` permit (with multi-org switching).
2. **`Org Team` Management Page (`src/modules/president/pages/org-team.vue`):** Real President adds/removes Org Members, sets optional cosmetic `display_title`, assigns 4 plain-English Presets (or customizes individual powers with optional expiry), manages Acting Presidents, and views the Grant Audit History. Acting Presidents see a read-only view.
3. **Scoped Personal Assistant DM (`inbox.vue`, `room.vue`, `personal-proposal-card.vue`):** Remove hardcoded `'PRESIDENT' as const`, render **power-aware starter chips**, handle partial revocation (`missing_powers`, keeping `Cancel` actionable!) cleanly distinct from full DM revocation (`403` on `GET /proposals/{id}`).
4. **Core-Authoritative Group Assistant Tab (`chat.repository.api.ts`, `group-info.vue`):** Gate both the `Assistant` tab AND repository data fetching (`knowledge`, `escalations`, `eligible activities`) + enable/link/unlink actions on `isLeader || canManageAssistant`, while keeping Messaging group admin actions (invites, promote/demote, delete group) gated strictly on `isLeader`.

**Android `app-plus` & Cross-Platform Guardrails (mandatory per `cams-h5/AGENTS.md`):**
- Zero direct `window.*`, `document.*`, `navigator.*`, `new URL`, `TextEncoder`, `atob`, or `replaceAll` in shared `.ts`/`.vue` code (enforced by `npm test` → `src/app/resources/cross-platform-guardrails.test.mjs`).
- Use `var(--app-safe-top, env(safe-area-inset-top, 0px))` and `var(--app-safe-bottom, env(safe-area-inset-bottom, 0px))` on all new pages and bottom sheets (`up-popup`).
- Any new page calling `onPullDownRefresh()` MUST declare `"enablePullDownRefresh": true` in `src/pages.json`.
- Register `PRESIDENT_ORG_TEAM` in **BOTH** `APP_ROUTES` **AND** `PROTECTED_ROUTES` inside `src/app/routes/app-routes.ts` (`:51-82`, checked by `isProtectedRoute` `:100-103`)!
- Before PR: run `npm run type-check && npm test && npm run test:push && npm run build:android`, and attach compressed 430×932 and 360×800 headless Chrome before/after screenshots to the PR (never commit screenshots).

---

## 2. Exact TypeScript Wire & View Contracts

### 2.1 Auth & Organizer Role Models (`src/app/data/models/auth.models.ts` & `president.models.ts`)

Add `MeOrganizationRole` to `src/app/data/models/auth.models.ts` (typing `AuthMeResponse.organization_roles?: MeOrganizationRole[]`), and replace the president-only `OrgRoleSummary` + `getActivePresidentRole` helper in `src/app/data/models/president.models.ts`:

```ts
export type OrganizerRoleKind = 'PRESIDENT' | 'MEMBER' | 'ADMIN';

export interface MeOrganizationRole {
  org_id: number;
  org_name: string;
  role: string; // 'PRESIDENT' | 'MEMBER'
  is_active: boolean;
  is_acting: boolean;
  display_title?: string | null;
  powers?: string[];
  can_manage_members?: boolean;
}

export interface ManageableOrgSummary {
  orgId: number;
  orgName: string;
  role: 'PRESIDENT' | 'MEMBER';
  isActing: boolean;
  isRealPresident: boolean;
  displayTitle: string | null;
  powers: string[];
  canManageMembers: boolean;
}
```

**Derivation rule (`getManageableOrgRoles(rawRoles)`):**
- Note: Core V3 `/api/auth/me` filters out inactive organizations (`Organization.is_active == True`) and always populates `powers[]` for student roles (platform `ADMIN` uses the separate Admin interface rather than the student Manage tab).
- Filter entries where `is_active === true` AND (`(Array.isArray(powers) && powers.length > 0)` OR `(powers === undefined && role === 'PRESIDENT')` — backward-compat fallback only when `powers` is absent on pre-V3 servers).
- Deterministic sort order: real `PRESIDENT` first → `Acting President` → powered `MEMBER` → `orgId ASC`.
- **Helper predicates on the selected org:**
  - `hasPower(org, power)`: `org.powers.includes(power)` (or `org.role === 'PRESIDENT'` when legacy `powers` is empty/absent).
  - `canManageTeam(org)`: `org.canManageMembers === true` (real President only).
  - `canViewTeam(org)`: `org.role === 'PRESIDENT'` (real or acting).

### 2.2 Critical Manage-Tab Visibility & Anti-403-Bounce Wiring

1. **First-time powered member shortcut sync (`me.vue` & `home.vue`):**
   - Today `home.vue` and `me.vue` render the bottom `Manage` tabbar item via `usePresidentShortcutTab()` (`src/app/core/services/president-shortcut.service.ts:14-38`), which only writes the shortcut inside `usePresidentOrg()` AFTER visiting a President page!
   - **Fix in `src/modules/student/pages/me.vue` (`loadAccount`, `:98-115`):** Call `getManageableOrgRoles(response.organization_roles)`. If `manageableOrgs.length > 0`, immediately call `rememberPresidentShortcut()` (and refresh `showPresidentTab`); if `manageableOrgs.length === 0`, call `removePresidentShortcut()`.
   - Show the `Me → Manage` card (`me.vue:645-654`) whenever `manageableOrgs.length > 0` with dynamic subtitle: real President → `"Manage organization"`, Acting President → `"Acting President"`, powered Member → `org.displayTitle || "Organization helper"`.
2. **Prevent section-level `403` bounces (`use-president-org.ts:26-37`):**
   - Today `handlePresidentApiError` treats **any** `403` as full president revocation and bounces the user out of Manage!
   - **Fix:** Update `handlePresidentApiError` to re-check `/api/auth/me` (`getManageableOrgRoles`) on `403`: ONLY clear the shortcut and bounce out of Manage when the user now holds `0` manageable orgs. Otherwise show a clean toast (`"You don't have permission for this action"`) without kicking the user out of the page!
3. **Skip unauthorized API calls on Manage pages (not just buttons!):**
   - **`president-activity-list.vue`:**
     - Show org selector pill in header when `orgs.length > 1`.
     - Show **`Org Team`** chip when `canViewTeam(org)` (subsuming the buried Acting President chip).
     - Gate **`+ Create Activity`** on `hasPower(org, 'activity.create')`.
     - Gate **`Find Student`** (`:481`) on `hasPower(org, 'attendance.read_stats')`.
     - Gate **`Blocks`** on `org.role === 'PRESIDENT'` (until V3-M3 activates `block.manage`).
     - **CRITICAL (`:276-292`, `:532`):** Skip calling `getSessionWindows()` when `!hasPower(org, 'attendance.manage') && !hasPower(org, 'attendance.read_stats')`, and only mount `PresidentVolunteerManager` when `hasPower(org, 'volunteer.manage')`!
     - *(Note: on the `Draft` tab, `GET /api/activities?status=DRAFT&org_id=<orgId>` passes `org_id` explicitly so Core's new `activity.read_internal` gate succeeds cleanly.)*
   - **`president-activity-detail.vue`:**
     - **CRITICAL (`:98-133`, `:524`):** In `refresh()`, skip calling `getSessionWindows()` / `getSessionStats()` unless `hasPower(org, 'attendance.read_stats') || hasPower(org, 'attendance.manage')`, and only mount `PresidentVolunteerManager` (`src/modules/president/components/president-volunteer-manager.vue`) when `hasPower(org, 'volunteer.manage')`!
     - Gate **Publish** on `hasPower(org, 'activity.publish')`.
     - Gate **Add/Edit/Delete Session** on `hasPower(org, 'activity.edit')`.
     - Gate **Registrations / Review** on `hasPower(org, 'registration.read')` / `hasPower(org, 'registration.review')`.
     - Gate **Attendance Roster** on `hasPower(org, 'attendance.read_stats') && hasPower(org, 'registration.read')` (both are included in the `event_ops` preset!).
     - Gate **Session Stats** on `hasPower(org, 'attendance.read_stats')`.
     - Gate **Start / Extend Window** on `hasPower(org, 'attendance.manage')`.
     - Gate **Special Checks / Blocks** on `org.role === 'PRESIDENT'` (until V3-M3).

### 2.3 Org Team API DTOs (`src/modules/president/models/org-team.models.ts`)

```ts
export interface PowerCatalogItem {
  id: string;
  category: string;
  label: string;
  description: string;
  implies: string[];
  risk_level: 'low' | 'medium' | 'high';
}

export interface PowerPresetItem {
  id: string;
  label: string;
  description: string;
  direct_powers: string[];
  effective_powers: string[];
}

export interface PowerCatalogResponse {
  powers: PowerCatalogItem[];
  presets: PowerPresetItem[];
}

export interface OrgMemberPowerGrantItem {
  power: string;
  granted_at: string;
  expires_at: string | null;
}

export interface OrgMemberDetail {
  student_id: number;
  university_id: string;
  name: string;
  department: string | null;
  year: number | null;
  display_title: string | null;
  is_also_acting_president: boolean;
  assigned_at: string | null;
  direct_powers: OrgMemberPowerGrantItem[];
  effective_powers: string[];
}

export interface OrgMemberListResponse {
  org_id: number;
  can_manage_members: boolean;
  president: {
    student_id: number;
    university_id: string;
    name: string;
    display_title: string | null;
    assigned_at: string | null;
  } | null;
  acting_presidents: Array<{
    student_id: number;
    university_id: string;
    name: string;
    assigned_by_user_id: string | null;
    assigned_at: string | null;
  }>;
  members: OrgMemberDetail[];
}

export interface OrgPowerAuditEntry {
  id: number;
  student_id: number;
  student_name: string;
  university_id: string;
  power: string;
  granted_by_user_id: string | null;
  granted_by_name: string | null;
  granted_at: string;
  expires_at: string | null;
  revoked_by_user_id: string | null;
  revoked_by_name: string | null;
  revoked_at: string | null;
  revoke_reason: string | null;
}

export interface OrgPowerAuditResponse {
  org_id: number;
  entries: OrgPowerAuditEntry[];
}
```

### 2.4 Chat & Personal Assistant DTO Updates (`src/modules/chat/models/chat.models.ts` & `chat.types.ts`)

1. **`PersonalDmOrgResponse` & `PersonalAssistantDmInfo`:**
   - Widen `role` from `'PRESIDENT'` → `'PRESIDENT' | 'MEMBER' | 'ADMIN'`.
   - Add `display_title?: string | null` (`displayTitle: string | null`) and `powers?: string[]` (`powers: string[]`).
   - **CRITICAL FIX in `src/modules/chat/data/api/chat.repository.api.ts:672-687` (`mapPersonalDmResponse`):** Remove hardcoded `role: 'PRESIDENT' as const`; map `role: org.role`, `displayTitle: org.display_title ?? null`, `powers: Array.isArray(org.powers) ? org.powers : []`.
2. **`ProposalDetailResponse` & `ProposalDetail`:**
   - Add optional `missing_powers?: string[]` (`missingPowers: string[]`, defaulting to `[]`).
3. **`GroupDetailResponse` (`MessagingGroupDetailResponse` in `chat.models.ts:140-149`) & `ChatConversation` (`chat.types.ts:191-214`):**
   - Add optional `can_manage_assistant?: boolean` on the wire model (`GroupDetailResponse` in Core `app/schemas/messaging.py:114`).
   - Add `canManageAssistant?: boolean` on `ChatConversation` (`chat.types.ts:191-214`).
   - Map `canManageAssistant: coreDetail?.can_manage_assistant ?? isManager` in `chat.repository.api.ts:3003-3053`.

---

## 3. `Org Team` Page UX (`src/modules/president/pages/org-team.vue`)

Register in:
- `src/pages.json` (`"enablePullDownRefresh": true`)
- `src/app/routes/app-routes.ts`: both `APP_ROUTES.PRESIDENT_ORG_TEAM` **and** `PROTECTED_ROUTES`!

### 3.1 Three Clean Tabs
1. **Members (default):**
   - Header summary: President badge (if `president !== null`) + member count + **`+ Add Member`** button (visible ONLY when `can_manage_members === true`).
   - Read-only banner for Acting Presidents: *"Only the organization President can add, remove, or change member permissions."*
   - Member cards show: Name, University ID, optional cosmetic `display_title` pill, matched Preset badge (or `"Custom · N powers"` / `"Member · No extra powers"`), optional expiry badge (`"Expires Jan 15"`), and `"Also Acting President"` badge when applicable.
   - Tapping a member (when `can_manage_members === true`) opens the **Edit Member Sheet** (`up-popup`):
     - Cosmetic Title input (`display_title`, optional, max 64 chars, placeholder e.g. `"Event Ops, Media Lead..."`).
     - **Quick Presets** (single-tap radio chips from `power-catalog.presets`, plus `"No extra powers"`):
       - **Event Ops** (`attendance.manage`, `registration.read`, `volunteer.manage`)
       - **Applications Reviewer** (`registration.review`)
       - **Activity Drafter** (`activity.create`, `activity.edit`)
       - **Event Manager** (all 10 live operational powers)
     - **Customize powers** collapsible accordion grouped by `category` showing checkboxes for `direct_powers` and muted `Auto-included` chips for implied powers.
     - Optional expiry quick presets (`No expiry` / `7 days` / `30 days` / custom future date).
     - **`Save Changes`** → calls `PATCH .../members/{sid}` (if title changed) and `PUT .../members/{sid}/powers`.
     - **`Remove Member`** (danger button with confirmation modal): disabled with inline tooltip *"Revoke acting president status first"* if `is_also_acting_president === true` (and handles `409 acting_president_active` cleanly).
2. **Acting Presidents:**
   - Reuses the existing Acting President management endpoints (`GET/PUT/DELETE /organizations/{org_id}/acting-president`), keeping add/revoke strictly `can_manage_members === true` (real President only).
3. **Change History (Audit):**
   - Loads `GET /organizations/{org_id}/power-audit?limit=50`.
   - Renders concise timeline rows in local time (`Asia/Shanghai`):
     - Granted: `Chandra granted Manage attendance windows to Rahim Ahmed · Dec 25, 18:00` (+ optional `Expires Jan 15`).
     - Revoked: `Chandra revoked Publish activities from Rahim Ahmed (member removed) · Dec 26, 09:12`.

### 3.2 Add Member Flow (Bottom Sheet)
1. Reuse debounced student search (`GET /students/search`, min 2 chars, 350 ms debounce, matching `src/modules/president/components/president-volunteer-manager.vue`).
2. Select student → optional cosmetic `display_title` → choose Preset (default `"No extra powers"`) or expand Customize powers → optional future expiry → **`Add Member`** (`POST /organizations/{org_id}/members`).

---

## 4. Scoped Personal Assistant & Group Info UX Updates

### 4.1 Power-Aware Starter Chips in `room.vue` (`src/modules/chat/pages/room.vue:133-138`)
Compute `personalStarterChips` from the union of `powers` across `personalDm.organizations`:
- Include `"Create a workshop"` & `"Clone a past activity"` ONLY if user holds `activity.create`.
- Include `"Today's attendance report"` ONLY if user holds `attendance.read_stats`.
- Include `"Open a check-in window"` ONLY if user holds `attendance.manage`.
- Include `"Assign volunteers for today's session"` ONLY if user holds `volunteer.manage`.
- Fallback if user holds only `activity.read_internal` / `registration.read` / `group_assistant.manage`: `"Show our upcoming activities"` / `"Check this week's schedule"`.
- Cap displayed empty-state chips at 4.

### 4.2 Mid-Flight Partial vs. Full Revocation (`room.vue` & `personal-proposal-card.vue`)
Distinguish the two revocation states explicitly (updating `room.vue:1365-1369` and `personal-proposal-card.vue:890-891`):
1. **Partial power revocation (`GET /proposals/{id}` returns `200` with `missingPowers.length > 0`):**
   - Do **NOT** set sticky `proposalForbidden = true`.
   - On `<PersonalProposalCard>`: hide/disable approval buttons (`Create & Publish`, `Save as Draft`, `Approve`), **keep `Cancel` enabled**, and render an amber/red banner: **`Permission removed`** — `"You no longer have permission to approve this action (<missingPowers>). Ask your organization President to update your access."`
   - When `POST .../decisions` returns `403 permission_denied`: attempt one `GET /proposals/{id}` refresh:
     - If `GET` returns `200` (partial revocation, proposal reverted to `pending_approval` with `missing_powers` or stripped `"publish"` variant) → update the card in place and toast the server message!
     - If `GET` ALSO returns `403` (full DM access revoked) → set `proposalForbidden = true` (all buttons disabled) and toast `"Organizer access is no longer active"`.
2. **Full DM revocation (`GET /proposals/{id}` returns `403`):**
   - Set `proposalForbidden = true`, disable all buttons (including `Cancel`), and refresh `personalDm` eligibility (`openPersonalAssistantDm()`).

### 4.3 Complete Core-Authoritative Group Assistant Wiring (`chat.repository.api.ts` & `group-info.vue`)
Update **all** four places (not just the tab header!) so a `group_assistant.manage` non-manager gets a fully functional Assistant tab without Messaging admin controls:
1. **`src/modules/chat/data/api/chat.repository.api.ts:3003-3081`:**
   - Map `canManageAssistant = coreDetail?.can_manage_assistant ?? isManager` onto `ChatConversation`.
   - Fetch `knowledge`, `escalations`, and `eligibleActivities` when `assistantEnabled && (isManager || canManageAssistant)` (and fetch `eligibleActivities` when `!assistantEnabled && (isManager || canManageAssistant)` so enablement works!).
2. **`src/modules/chat/pages/group-info.vue`:**
   - Compute `canManageAssistant = computed(() => conversation.value?.canManageAssistant === true || isLeader.value)`.
   - Gate the **`Group | Assistant`** tab bar (`:877`) on `isLeader || canManageAssistant`.
   - Gate `canEnableAssistant` (`:90-98`), `assistantEnableMuted`, and `<LinkedActivities :can-manage="canManageAssistant">` (`:1178-1185`) on `canManageAssistant` instead of `isLeader`.
   - Update **both** stale copy strings: `:295` (`"Only an organization president, authorized member, or activity creator can change linked activities"`) AND `:1172-1176` (`"Only an organization president, authorized member, or activity creator can enable the assistant for a group."`).
   - Keep `canViewInvite` (`:157`) and Messaging group admin controls (promote/demote managers, delete group) gated strictly on `isLeader` (`caller_role === 'manager'`).

---

## 5. Mock Mode Scenarios (`src/modules/chat/data/mock/`)

Add deterministic mock fixtures so `V3-UI` can be built and verified via headless Chrome before live backend merge:
1. **Real President (`president`):** full `Org Team` management (Members + Acting Presidents + Audit tabs), Preset selection, custom power toggles, member removal blocked while Acting President.
2. **Activity Drafter Member (`member_drafter`: `activity.create`, `activity.edit`, `activity.read_internal`):** sees `Manage` tab & Personal Assistant DM, opens Manage Activity & Drafts with zero `403` bounces (attendance windows/stats skipped), starter chips show create/clone only, proposal card shows **`Save as Draft`** only with publish blocker note.
3. **Event Ops Member (`member_ops`: `attendance.manage`, `registration.read`, `volunteer.manage`, `attendance.read_stats`, `activity.read_internal`):** starter chips show attendance/volunteers only, opens Attendance Roster & Session Stats cleanly, cannot see `+ Create Activity` or `Org Team`.
4. **Partially Revoked Proposal Card:** `pending_approval` proposal with `missing_powers: ["activity.publish"]` renders disabled approval buttons + clear revocation banner while `Cancel` remains enabled.
5. **Group Assistant Member (`group_assistant.manage`, not Messaging `manager`):** sees populated `Assistant` tab (`knowledge`, `escalations`, `settings`, `linked activities`) in `group-info.vue` without Messaging invite/delete controls.

---

## 6. Verification Checklist (`cams-h5`)
- `npm run type-check`
- `npm test` (runs unit tests — add tests for `getManageableOrgRoles`, `handlePresidentApiError` non-bounce, `mapPersonalDmResponse` role widening, power-aware starter chips, partial vs full revocation card state, and `canManageAssistant` data-fetching/gating — AND runs `src/app/resources/cross-platform-guardrails.test.mjs` and `src/app/resources/android-compat.test.mjs`)
- `npm run test:push` (verifies `build:h5` + `tests/webpushr-build.test.mjs`)
- `npm run build:android` (required because `src/pages.json` adds `org-team`)
- Headless Chrome verification at `430×932` and `360×800` (zero horizontal overflow) with before/after screenshots attached to the PR.
