# V2 Architectural Decisions: Personal Assistant DM, Core-Local Execution & Parallel Contracts • 23 December 2026

Accepted for V2-M0 contract freeze across `Campusly-Core`, `campusly-ai-engine`, and `cams-h5` (with zero changes to frozen `campusly-messaging-engine` Schema v6 / F8). Extends [Founding decisions](foundation.md), [M2 decisions](m2-leader-panel.md), [M3a decisions](m3a-core-integration.md), and [M4a decisions](m4a-draft-recheck-hardening.md).

**1. Dedicated per-organizer Personal Assistant DM (`human:<user_id> ↔ agent:pa-<user_id>`) on unmodified Messaging Schema v6.**
- Product requirement: there is no shared personal assistant. Every eligible organizer (active `PRESIDENT`, acting `PRESIDENT`, or `ADMIN` in V2) receives their own private 1:1 `direct` conversation with a dedicated `agent` principal (`pa-<user_id>`), provisioned lazily via `POST /api/messaging/assistant/personal-dm`.
- Messaging membership enforces hard per-organizer isolation with zero changes to `campusly-messaging-engine` (Schema v6 already supports canonical `direct` conversations between `human` and `agent` principals and member-scoped F8 subscriptions).
- AI Engine upgrades `F8Consumer` to bounded concurrent consumption across both `groups.agent_sub` and `personal_dms.agent_sub` while preserving M4a's zero-gap `410 cursor_expired` `needs_resync` recovery on personal DMs.

**2. Zero write scopes on AI Engine — Core-local atomic transactional execution (`C7` + `C10`).**
- Every `/ai-tools/v2/*` route called by AI Engine is strictly **read-only or dry-run validation** (`POST /ai-tools/v2/proposals/validate`). AI Engine never receives Core write credentials, eliminating any possibility that prompt injection or an engine compromise could fabricate an unapproved mutation.
- On an organizer's button tap (`POST /api/messaging/assistant/proposals/{id}/decisions`), Core executes a 3-step protocol:
  1. `Core → AI`: `POST /v1/proposals/{id}/begin-decision` locks the exact `(proposal_id, revision)` from `pending_approval` → `executing` (blocking concurrent chat edits from superseding mid-tap) and returns the canonical action bundle and `content_hash`.
  2. `Core` single PostgreSQL transaction: recomputes `content_hash` (binding `proposal_id`, `revision`, `org_id`, `variant`, and ordered `actions`), re-checks `PermissionService` (`C6`) and optimistic `expected_versions`, inserts `ai_approval_receipts` (`UNIQUE (proposal_id, revision, user_id)`, unique `idempotency_key = f"{proposal_id}:{revision}:{variant}"`), executes the full action bundle atomically (e.g., `create_activity_bundle` with sessions + optional publish, or `create_attendance_window + assign_session_volunteers`), and commits.
  3. `Core → AI`: `POST /v1/proposals/{id}/finalize-decision` syncs terminal status and enqueues the DM confirmation reply.
- If Step 3 blips, Core's committed `ai_approval_receipts` row remains authoritative: `GET /api/messaging/assistant/proposals/{id}` overlays receipt state so stale Approve buttons never appear, and Core's APScheduler sweep reconciles unsynced receipts idempotently.

**3. Multi-turn proposal revision state machine (`r1 → r2 → r3`) with two-button receipt binding.**
- Real organizers iterate across turns and ask side questions mid-draft. Each Personal DM holds at most one active editable proposal (`pending_approval` or `executing`):
  - Read-only queries (activity lookups, attendance reports, policy questions) run without modifying or superseding the active proposal.
  - Refinement prompts merge patches onto the current revision, dry-run validate via Core, supersede `r1`, persist `r2` with explicit `changes_from_previous`, and post a new Proposal Card.
  - Publish-ready `create_activity_bundle` cards offer two buttons (`Create & Publish` and `Save as Draft`), with `variant` (`"publish"` vs `"draft"`) hashed directly into `ai_approval_receipts` so a draft tap can never be upgraded to a publish.
  - Chat text never executes writes; only an authenticated H5→Core button tap does.

**4. Compact Messaging `metadata` v2 pointer + live Core card hydration.**
- Messaging Schema v6 enforces a strict 4,096-byte `metadata` limit and immutable messages. Multi-session blueprints with `questionnaire_schema` can exceed 4 KB and change state after sending (`pending_approval` → `superseded` / `executed` / `cancelled`).
- Outbound Personal DM messages carry compact `metadata` (`v: 2`, `< 1.5 KB`, `kind: "proposal" | "report" | "reply"`, `proposalId`, `revision`, short preview, and quick-reply `suggestions` chips) plus plain-text `text` fallback, while `cams-h5` hydrates live card details and button state from `GET /api/messaging/assistant/proposals/{proposalId}`.

**5. Thin `PermissionService` (`C6`) and guarded Core `PATCH /api/activities/{id}`.**
- Core centralizes V2 organizer checks behind named capability strings (`activity.create`, `activity.edit`, `activity.publish`, `attendance.manage`, `attendance.read_stats`, `volunteer.manage`, `personal_assistant.use`), initially granted to active `PRESIDENT` (real + acting) and `ADMIN`. Future delegated member permissions modify only `PermissionService`.
- Core adds `PATCH /api/activities/{activity_id}` supporting full supported-config edits on `DRAFT` activities (including simple `questionnaire_schema`) and guarded live edits on `PUBLISHED`/`ACTIVE` activities (auto-syncing `start_date`/`end_date` with sessions, invalidating Redis caches, and triggering V1's M4a conflict re-check). Team mode, stamp rules, and certificates remain explicitly excluded in V2.

**6. Campus timezone bridge (`Asia/Shanghai` → UTC) & unambiguous student resolution.**
- Core stores UTC and H5 converts UTC to local time (`Asia/Shanghai`). Because chat messages contain relative natural-language phrases (*"today"*, *"next Friday 2–5pm"*), AI Engine parses relative phrases using configurable `CAMPUSLY_AI_DEFAULT_TIMEZONE=Asia/Shanghai` and outputs UTC ISO-8601 timestamps to Core.
- Volunteer resolution searches all university students via Core (`VolunteerService.search_students`); ambiguous names trigger clickable quick-reply disambiguation chips (`Name · University ID · Dept`) and never silently guess a student.
