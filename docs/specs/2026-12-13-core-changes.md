# Core changes needed for the AI Engine

**Date:** 13 December 2026
**For:** Campusly Core (`CAMS`, staging at `89f46bf`)
**Design:** [Campusly AI Engine design](2026-12-13-campusly-ai-engine-design.md)

Ordered by dependency. Each item names what exists today so it can be implemented without re-reading the design. Items marked **Slice 2** can wait until the first AI slice is accepted.

---

## C6 — Check powers, not titles (do first)

**Today:** permission checks are title-based and spread out: `require_president`, `require_president_of_org` (`app/api/dependencies/auth.py`), `ActivityPermissionVerifier.verify_create_permission / verify_modification_permission / verify_review_permission` (`app/api/dependencies/activities.py`), `OrganizationRole.role ∈ {PRESIDENT, VICE_PRESIDENT, MEMBER}` (`app/models/organization_role.py`).

**Change:** one service, e.g. `PermissionService.can(user, power, resource) -> bool` plus `who_can(power, resource) -> list[user]` (used to find approvers for business actions) with named powers (`activity.create`, `activity.edit`, `activity.publish`, `attendance.manage`, `activity.read_stats`, …). Initially it maps every power to "active PRESIDENT of the resource's organization" (or admin), preserving current behavior. Existing dependencies call it.

**Why:** the AI Engine and Core's AI endpoints ask "can this user do X on Y?" and never know about presidents. Delegated powers later (grants to a person, or to the leaders of a group) change only this service.

---

## C4 — Service authentication with the AI Engine

**Today:** Core signs its own user tokens with `SECRET_KEY` / `settings.ALGORITHM` via `python-jose` (`app/core/security.py`). No service-to-service auth.

**Change:**
- Core holds an Ed25519 private key for **Core→AI** credentials: `typ` (AI request), `kid`, `iss` (Core), `aud = campusly-ai-v1`, `sub` (Core service), `actor_id`, `organization_id`, `scope`, `iat`, `exp` (≤ 10 min), `jti`.
- Core verifies **AI→Core** credentials with the AI Engine's configured public key: `aud = campusly-core-ai-tools-v1`, exact issuer, EdDSA only, `kid` selection, bounded skew, required expiry, exact scopes.
- Keys come from configuration, never from token-supplied URLs; overlapping `kid`s for rotation. Never log tokens.
- Mirror the Messaging engine's validation rules (`campusly-messaging/docs/contracts/protocol.md`) but with separate keys and audiences.

---

## C1 — Messaging integration (Messaging roadmap F7)

**Today:** Core and H5 do not use the standalone Messaging engine.

**Change:**
- Issue Messaging credentials for logged-in users: `typ messaging+jwt`, `aud campusly-messaging-v1`, configured app, `kind=human`, stable `sub` (decide: user UUID string `users.id`), scopes (`join send history leave discover invites:read invites:write`), ≤ 10 min. Endpoint for H5 to fetch/renew.
- A service principal for Core with `provision members:write invites:write invites:read` (plus `members:read` once Messaging M4 exists) to provision and manage groups.

---

## C2 — Space registry and provisioning

**Change:** a table, e.g. `spaces`:

| Column | Meaning |
|---|---|
| `id` | Space id |
| `conversation_id` | Messaging conversation UUID (unique) |
| `org_id` | Owning organization (NULL for `assistant_dm`: one assistant per user across organizations) |
| `kind` | `assistant_dm` · `org_group` · `activity_group` |
| `activity_id` | Set for `activity_group` |
| `owner_user_id` | Set for `assistant_dm` |
| `agent_sub` | Messaging subject of the space's agent (e.g. `sp-<id>`; for DMs the user's assistant subject) |
| `agent_joined_seq` | Last message `seq` of the conversation at the moment the agent became a member (0 for new groups); the agent never reads below it |
| `title`, `created_by`, `created_at`, `archived_at` | — |

Behavior:
- **Activity group auto-creation** when an activity is **published** (never for drafts): provision a Messaging group with members creator + president as `manager` and the space's agent as `member`; keyed provisioning (`client_key`) so retries are safe.
- **Org groups**: organization leaders can create any number of named groups; creator becomes `manager`; agent added as member.
- **Leaders**: adding/removing leaders goes through Core → Messaging `members/role` (service). Messaging stays the source of truth for roles.
- **Assistant DM**: get-or-create for any user who holds an organizer power or leads any group (MVP), as a direct conversation `human:<user>` ↔ `agent:<assistant sub>`. AI-facing endpoint: "get or create the assistant DM for user U" (used to deliver approval and escalation cards).
- Read endpoints for the AI Engine (AI→Core auth): resolve a conversation → space; list spaces (all, or per organization) for startup reconciliation.
- Emit `space.created` / `space.archived` events (C8).

---

## C3 — Agent credential minting

**Why:** Messaging trusts one issuer (Core). The AI Engine needs to act as each agent principal.

**Change:** endpoint for the AI Engine (AI→Core auth, scope e.g. `agent-credentials:issue`): given an `agent_sub` registered in `spaces`, return a short-lived `messaging+jwt` with `kind=agent`, that subject, and scopes `send history` (+ F8 consumer scope). Refuse `kind=human`/`service`, unknown subjects, and archived spaces. Audit each issuance.

---

## C12 — Principal directory

**Change:** resolve Messaging principals to display data for H5 and the AI Engine: `human:<sub>` → student display name/avatar; `agent:<sub>` → agent display name (e.g. "Python Club Assistant") and the organization/space it speaks for. Batched lookup endpoint. (Likely part of F7 regardless.)

---

## C5 — Capability API for agents

Prefix suggestion: `/internal/ai/v1`. AI→Core auth only. Every call carries either `actor_id` (assistant DM context; checked with C6; tool calls name the organization explicitly) or `space_id` (group context). Typed request/response models; no generic query endpoint.

**Audience view (group context):** a dedicated response model, not the existing student `ActivityDetailResponse` (which includes `reviewer_emails` and `questionnaire_schema`). Published activities only. Allowed: title, description, category, sessions (dates, times, venues), registration open/close, capacity, remaining spots, waitlist enabled and length, team mode and size, stamp-rule descriptions, essentials. Plus, only when `subject_id` equals the asker: that student's registration, waitlist position and check-in status. Everything else is excluded.

**Reads (Slice 1):**
- List organization activities (filters: status, date range, text).
- Activity details (incl. sessions, venues, registration window, capacity, waitlist settings, team mode, stamp rules).
- Registration summary (registered, capacity left, waitlist length, deadline).
- A student's own registration/waitlist status (only when that student is the asker).
- Attendance summary per session/window.
- Activity creation schema: supported fields, enums and constraints taken from the real create/update request models (so the agent never invents configuration).

**Reads (Slice 2):** students registered but not checked in for the current window (ids for mentions); window open/close times.

**Validation:** `validate_activity_draft` — runs the same validation as create without writing; returns field errors.

**Writes (Slice 1, executed only with approval receipts, see C7):**
- Create activity (+ sessions, stamp rules) — idempotent (C10).
- Update activity fields; publish activity.

**Writes (Slice 2):** open/close attendance window.

Each write: verify receipts for the proposal revision, re-check every approver's power with C6 at execution time, execute idempotently, return a canonical receipt (object id, revision, timestamp).

---

## C7 — Approval receipts and AI proxy endpoints for H5

**Change:**
- Table `ai_approval_receipts`: `proposal_id`, `revision`, `user_id`, `decision (approve|reject|answer)`, `content_hash` (SHA-256 of the exact text or action payload approved; for `answer`, the leader's typed text), `decided_at`; unique on `(proposal_id, revision, user_id)`.
- Business-action execution (C5 writes) requires at least one `approve` receipt for the exact revision from a user who passes `can()` at execution time.
- H5-facing endpoints (user session):
  - `POST /ai/proposals/{id}/decisions` `{revision, decision}` → store receipt → forward to AI Engine (Core→AI auth, `actor_id` = user).
  - `GET /ai/proposals/{id}` → proxy to AI Engine (for card rendering).
  - `POST /ai/drafts` (tap-and-hold: conversation id, message ids) and `GET /ai/drafts/{id}` → proxy; Core checks the user can read that conversation by fetching through Messaging with the user's own credential or by trusting H5-supplied text only from the user's own session (decide; prefer Core fetching message ids).
  - `GET/PATCH /ai/spaces/{space_id}/agent` (mode, approval count, pause) → leaders only (check Messaging role) → proxy.
- Core never lets H5 call the AI Engine directly in the MVP.

---

## C8 — Event feed for the AI Engine

**Today:** APScheduler (`app/core/scheduler.py`), a registration worker (`app/workers/registration_worker.py`); no outbox.

**Change:**
- Table `ai_events` (id bigserial, `event_id` uuid, `type`, `org_id`, `activity_id`, `payload` JSON, `created_at`), written **in the same transaction** as the business change.
- Event types (Slice 1): `activity.created`, `activity.updated` (with changed fields), `activity.published`, `space.created`, `space.archived`. (Slice 2): `attendance_window.opened`, `attendance_window.closing`, `registration.closing`, `waitlist.promoted`.
- `GET /internal/ai/v1/events?after=<id>&limit=` (AI→Core auth), ordered by id; retention ≥ 7 days.

---

## C10 — Idempotent creation

**Today:** `POST /activities` and `POST /activities/{id}/sessions` have no idempotency key. `team_registration` already uses a `(actor, activity, idempotency_key)` unique constraint — reuse that pattern.

**Change:** accept an idempotency key on activity creation (and the composite create used by C5): same key + same payload → original result; same key + different payload → conflict.

---

## C9 — Activity essentials (Slice 2)

**Change:** `activity_essentials` (activity_id, ordered items: `{kind: link|deadline|requirement|note, label, value, updated_by, updated_at}`), editable by the activity group's leaders (C6 power `activity.edit_essentials` plus Messaging manager role), readable by registered students; exposed via C5 and to H5 for the pinned card.

---

## C11 — Volunteer membership data (owner: in progress)

Record which members volunteered for which session/activity (beyond the existing QR-scanner `session_volunteer`). Used post-MVP for volunteer calls and member participation lists.

---

## Suggested implementation order

1. C6 permissions abstraction
2. C4 service auth
3. C1 Messaging integration
4. C2 space registry + activity group auto-creation
5. C12 principal directory
6. C3 agent credentials
7. C5 reads + validation, C10 idempotency
8. C8 event feed
9. C7 approval receipts and proxy endpoints, then C5 writes
10. Slice 2: C5 slice-2 reads/writes, C8 slice-2 events, C9 essentials
