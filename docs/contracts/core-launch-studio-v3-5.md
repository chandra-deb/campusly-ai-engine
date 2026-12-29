# Core ↔ AI Engine ↔ H5 Contract: Launch Studio (V3.5)

**Status:** Frozen (M0) — Additive, backwards-compatible over V2 / V3-M1 / V3-M2 / V3-S1 and frozen `campusly-messaging` Schema v6 (`f8-verified`).  
**Scope:** Team Mode + Multi-Role Related Activities + One-Tap Launch & Announce (`post_publish_notice`) + Safe Narrowing `ProposalDecisionOverrides` + Group Targeting Enrichment + V3-S1 Scheduler Enablement.

All DTOs use strict `extra="forbid"`. Every new field is optional with a safe default so existing V2/V3 clients, persisted `proposal_revisions`, and committed `ai_approval_receipts` remain valid with **zero database migrations** in either `CAMS` or `campusly-ai-engine`.

---

## 1. Action Schema Additions (`CAMS` `app/schemas/ai_tools_v2.py` ↔ `campusly-ai-engine` `core/v2_models.py`)

### 1.1 `LaunchNoticeSpec` (`extra="forbid"`)

Attached optionally as `post_publish_notice` on `CreateActivityBundleAction` and `PublishActivityAction`:

```json
{
  "conversation_ids": ["<uuid>", "..."],
  "title": "Debate Cup Open for Registration",
  "text": "Registration is now open for 8 teams (4 members each) and 60 audience seats!",
  "save_as_knowledge": false,
  "knowledge_topic": null,
  "knowledge_statement": null,
  "include_created_group": false
}
```

Validation rules (enforced identically in Core and AI Engine):
- `conversation_ids`: `1..25` distinct canonical lowercase UUID strings.
- `title`: optional `str`, stripped, `<= 120` chars and `<= 360` UTF-8 bytes; blank-only becomes `None`.
- `text`: required `str`, stripped, `1..2000` chars; `format_notice_wire_text(title, text)` must be `<= 7600` UTF-8 bytes (`_MAX_WIRE_TEXT_BYTES`).
- `save_as_knowledge`: `bool = False`.
- `knowledge_topic` (`<= 120` chars) and `knowledge_statement` (`<= 1000` chars): must be omitted/`null` when `save_as_knowledge` is `false`.
- `include_created_group`: `bool = False`. Must be `false` if the parent action has `create_group=false`.

### 1.2 `RelatedRoleSpec` (`extra="forbid"`)

Represents one linked child role activity (`parent_activity_id = host.id`) created atomically inside `CreateActivityBundleAction`:

- `role_label: str` (`1..60` chars, stripped, non-blank)
- `title: Optional[str] = None` (`3..255` chars if provided; defaults to Host `title` at execution)
- `description: Optional[str] = None`
- `entry_mode: Literal["REGISTERED", "WALK_IN"] = "REGISTERED"`
- `registration_mode: Literal["INDIVIDUAL", "TEAM"] = "INDIVIDUAL"`
- Individual fields: `max_participants: Optional[int] > 0`, `has_waitlist: bool = False`, `waitlist_max: Optional[int] > 0`
- Team fields: `team_size_min: Optional[int] >= 1`, `team_size_max: Optional[int] >= 1`, `max_teams: Optional[int] > 0`, `max_waitlisted_teams: Optional[int] > 0`, `team_grace_seconds: Optional[int] > 0`
- Window / priority / approval / questionnaire: `registration_open`, `registration_close` (UTC), `priority_departments`, `priority_academic_levels`, `required_platform_for_competition`, `requires_approval: bool = False`, `questionnaire_schema`, `questionnaire_questions`, `reviewer_emails`
- `eligible_session_numbers: Optional[list[int]] = None`: 1-based Host session numbers; `None` means eligible for all Host sessions (`applies_to_all_roles=True`). When provided, must be non-empty distinct integers in `1..len(host.sessions)`.

Mode invariants (applied identically to both Host in `CreateActivityBundleAction` and each `RelatedRoleSpec`):
- `registration_mode == "INDIVIDUAL"`: all team fields (`team_size_min`, `team_size_max`, `max_teams`, `max_waitlisted_teams`, `team_grace_seconds`) MUST be `null`.
- `registration_mode == "TEAM"`:
  - `entry_mode` MUST be `"REGISTERED"`.
  - `team_size_min` and `team_size_max` MUST both be set with `1 <= team_size_min <= team_size_max`.
  - `max_participants` and `waitlist_max` MUST be `null`.
  - `max_waitlisted_teams` requires `has_waitlist=true`.
  - `requires_approval`, `questionnaire_schema`, `priority_departments`, `priority_academic_levels` MUST be empty/false.
  - `team_grace_seconds` may be `null` in the action; Core defaults from `settings.TEAM_MEMBERSHIP_GRACE_MINUTES * 60` and enforces `settings.TEAM_REGISTRATION_ENABLED` + `ActivityService.validate_team_settings(...)`.
  - If both `registration_open` and `registration_close` are set, `registration_open < registration_close`.

### 1.3 `CreateActivityBundleAction` (additive fields)

- `registration_mode: Literal["INDIVIDUAL", "TEAM"] = "INDIVIDUAL"`
- `team_size_min`, `team_size_max`, `max_teams`, `max_waitlisted_teams`, `team_grace_seconds`
- `role_label: Optional[str] = Field(default=None, max_length=60)`: when `related_roles` is non-empty and `role_label` is omitted/`null`, normalizes to `"Participant"`.
- `publish_children: bool = True`
- `related_roles: list[RelatedRoleSpec] = Field(default_factory=list, max_length=8)`
- `post_publish_notice: Optional[LaunchNoticeSpec] = None`

Cluster invariants on `CreateActivityBundleAction`:
- `role_label` is unique case-insensitively across Host + all `related_roles`.
- At most 1 member across Host + all `related_roles` may have `entry_mode == "WALK_IN"`.
- Every `eligible_session_numbers` entry on a child role must satisfy `1 <= n <= len(sessions)`.

### 1.4 `PublishActivityAction` (additive fields & TEAM lift)

- `publish_children: bool = False`
- `post_publish_notice: Optional[LaunchNoticeSpec] = None`
- `team_mode_unsupported` is lifted for `PublishActivityAction` (validates `ActivityService.validate_team_settings(..., first_session_start=..., publishing=True, enabling=True)` including `registration_open < registration_close <= withdrawal_deadline(first_session_start)`). Post-publish TEAM schedule/edit/scheduler mutations remain guarded with `team_mode_unsupported`.
- Within any `ValidateProposalInput` multi-action bundle, at most 1 action may carry `post_publish_notice`.

### 1.5 `PostGroupNoticeAction`

- `conversation_ids` max raised from `10` to `25` distinct UUIDs.

---

## 2. Safe Narrowing `ProposalDecisionOverrides`, C7 & C10 Invariants

### 2.1 `ProposalDecisionOverrides` (`extra="forbid"`)

Added as optional `overrides: Optional[ProposalDecisionOverrides] = None` on `H5 -> Core` `ProposalDecisionRequest` (`POST /api/messaging/assistant/proposals/{id}/decisions`):

```json
{
  "revision": 1,
  "decision": "approve",
  "variant": "publish",
  "overrides": {
    "send_notice": true,
    "selected_notice_conversation_ids": ["<uuid-1>"],
    "save_as_knowledge": false,
    "create_group": true,
    "publish_children": true
  }
}
```

All fields are optional (`None` = use AI-proposed value):
- `send_notice: Optional[bool] = None`
- `selected_notice_conversation_ids: Optional[list[str]] = None` (distinct lowercase UUID strings, max 25)
- `save_as_knowledge: Optional[bool] = None`
- `create_group: Optional[bool] = None`
- `publish_children: Optional[bool] = None`

### 2.2 C7 Cryptographic Integrity Invariant

- `compute_proposal_content_hash(proposal_id, revision, org_id, variant, actions)` remains bound **strictly to the immutable AI-proposed `actions`**.
- `overrides` NEVER mutates `actions`, NEVER adds new notice recipients, NEVER modifies notice copy, and NEVER widens permissions.
- An all-`None` `ProposalDecisionOverrides` normalizes to `None`.
- `overrides` is forbidden when `decision == "cancel"` (422).

### 2.3 Strict Contextual Narrowing Validation (422 `invalid_override`, zero-side-effect revert)

Core validates `overrides` BEFORE claiming the receipt slot or writing any business row. Any violation raises `422 invalid_override` with `record_failed_receipt=False` and `revert_to_pending=True` so the pending proposal is NOT burned:

1. `send_notice`:
   - If no action in the proposal carries `post_publish_notice`: `send_notice=True` is rejected (`422 invalid_override`). On standalone `PostGroupNoticeAction`, `send_notice=False` is rejected (use `decision="cancel"`).
   - On `variant="draft"`: `send_notice=True` is rejected (`422 invalid_override`).
2. `selected_notice_conversation_ids`:
   - Requires a proposed `post_publish_notice` (on `publish`/`execute`) OR standalone `PostGroupNoticeAction`.
   - Every UUID MUST be a member of the proposed `conversation_ids` (strict subset); ANY unknown UUID returns `422 invalid_override`.
   - When effective `send_notice` is `True`: if `selected_notice_conversation_ids` is empty AND NOT (`effective_create_group` and `notice.include_created_group`), returns `422 invalid_override` (cannot send to zero groups; set `send_notice=false` instead).
   - Canonicalized into the proposed `conversation_ids` order for deterministic storage & replay.
3. `save_as_knowledge`:
   - Requires a proposed `post_publish_notice` or `PostGroupNoticeAction` (else `True` -> `422`).
   - Rejected if `True` on `variant="draft"` or when effective `send_notice` is `False`.
   - When toggled `True`, Core derives valid `(topic, statement)` via `_derive_notice_knowledge` (falling back to notice title / activity title / `"Announcement"` and notice text `<= 1000` chars).
4. `create_group` & `publish_children`:
   - Require `CreateActivityBundleAction` or `PublishActivityAction`.
   - On `variant="draft"`: `create_group=True` / `publish_children=True` rejected (`422 invalid_override`); `False` allowed as no-op narrowing.
   - `publish_children=True` on a child `PublishActivityAction` is rejected (`422 invalid_override`).
   - Whenever `publish_children=True` is active on publish, Phase 1 validates publish invariants for EVERY child role being published inside the transaction.

### 2.4 C10 Idempotent Replay Invariant

- Effective `applied_overrides` (normalized `ProposalDecisionOverrides` or `None`) is persisted inside `AIApprovalReceipt.execution_result.applied_overrides` (and synced to `campusly-ai-engine` `proposals.execution_result.applied_overrides`).
- Replay of `(proposal_id, revision, decision="approve", variant)` with the **same** normalized `applied_overrides`: idempotent `200` replay from committed receipt (zero duplicate DB writes, zero duplicate notices).
- Replay of `(proposal_id, revision, decision="approve", variant)` with **different** normalized `applied_overrides`: **`409 proposal_already_decided`** (with `current_proposal`), matching mismatched-`variant` replay semantics so Core never lies about what was executed.

---

## 3. Two-Phase Execution Boundary (`post_publish_notice`)

**Zero DB transactions are ever held across Redis, Messaging, or AI Engine HTTP calls.**

1. **Dry-Run (`POST /ai-tools/v2/proposals/validate`):**
   - **Phase A (`SET TRANSACTION READ ONLY`):** validates Host + child roles (draft & publish invariants, team config/feature flag, cluster uniqueness/walk-in/session bounds) + `POWER_GROUP_NOTICE_SEND` + active same-org `MessagingGroup` lookup for all `post_publish_notice.conversation_ids` (cross-org UUID -> `403`, never leaks existence/names).
   - **Phase B (outside DB TX):** bounded Messaging member lookup (`Semaphore(5)`) verifying live `caller_role == "manager"` on every `conversation_id`, populating privacy-scoped `HydratedGroupOut.member_count`, and surfacing any ineligible groups as `not_group_leader` errors.
2. **Draft Execution (`variant="draft"`):**
   - Single atomic Core DB TX creates Host + sessions + child role drafts + `AIApprovalReceipt` and commits. Does **NOT** create a chat group or send `post_publish_notice`.
3. **Publish Execution (`variant="publish"` on `CreateActivityBundleAction`, or `variant="execute"` on `PublishActivityAction`):**
   - **Phase 1 (Atomic Core DB TX):**
     - Verifies C6 permissions (`POWER_ACTIVITY_PUBLISH`, plus `POWER_GROUP_NOTICE_SEND` if `effective_send_notice` is `True`).
     - Verifies all `effective_notice_cids` are active groups in `org_id` (cross-org -> `403`, missing -> `422`) and snapshots group metadata.
     - Claims C10 `AIApprovalReceipt`, creates/publishes Host + children (root-first locking for `PublishActivityAction`), reconciles scheduled actions, writes `ProposalExecutionResultOut` (with `created_role_activity_ids` and `applied_overrides`), commits.
   - **Phase 2 (Post-commit, outside DB TX):**
     - `run_publish_non_group_effects` for every published activity: attendance/block schedules, `schedule_team_activity` for `TEAM` (or waitlist/priority for `INDIVIDUAL`), Redis warm + `sync_cluster_redis_caches`, push notification for Host/standalone ONLY (`notify_students=False` for children), V1 AI cache refresh.
     - `ensure_activity_group_created` (if `effective_create_group` and `MESSAGING_ENABLED`, deterministic `client_key=pa-act-{activity_id}`).
     - If `effective_send_notice`:
       - Live Messaging `manager` verification (`_fetch_conversation_members_bounded`) on all existing `effective_notice_cids`. Any non-manager group is NEVER bypassed and is recorded in `failed_groups` with `error_code="not_group_leader"`.
       - Appends created activity group (deduped) if `include_created_group=True` and group creation succeeded.
       - Sends Official Notice via `send_message_as_human` with deterministic idempotency key `launch-notice-{proposal_id}-r{revision}-{conversation_id}` (valid `^[A-Za-z0-9._-]{1,128}$`) and `org_notice` metadata (`skipKnowledgeExtraction: true`).
       - Optionally saves group knowledge via `ai_client.create_group_knowledge` (`client_key=launch-notice-kb-{proposal_id}-r{revision}-{group_id}`, `activity_id=host_id`) for assistant-enabled groups.
     - Short post-commit DB TX updates `AIApprovalReceipt.execution_result` with `group_conversation_id`, `delivered_groups`, `failed_groups`, `knowledge_item_ids`, and updated `summary`.
   - **Step 3 (`POST /v1/proposals/{id}/finalize-decision`):** syncs the finalized receipt to AI Engine.

---

## 4. Additive Response DTO Enrichments

### 4.1 `ProposalExecutionResultOut`
- `created_role_activity_ids: list[CreatedRoleActivityOut] = Field(default_factory=list)` where `CreatedRoleActivityOut = {activity_id: int, role_label: str, status: str}`
- `applied_overrides: Optional[ProposalDecisionOverrides] = None`

### 4.2 `OrgGroupSummaryOut` & `HydratedGroupOut`
- `group_kind: Literal["org", "activity"] = "org"`
- `activity_title: Optional[str] = None`
- `is_recent_activity_group: bool = False` (`True` iff `group_kind == "activity"` and any linked activity is `DRAFT`/`PUBLISHED`/`ACTIVE` or `COMPLETED` within the last 30 days)
- `created_at: Optional[datetime] = None`

### 4.3 `OrganizerActivityDetailOut` & `OrgActivityListItemOut`
- `OrganizerRelatedRoleOut`: `activity_id`, `role_label`, `title`, `status`, `entry_mode`, `registration_mode`, `max_participants`, `has_waitlist`, `waitlist_max`, `team_size_min`, `team_size_max`, `max_teams`, `max_waitlisted_teams`, `team_grace_seconds`, `registered_count`, `waitlist_count`, `eligible_session_numbers`
- `OrganizerActivityDetailOut`: adds `parent_activity_id`, `role_label`, `related_roles: list[OrganizerRelatedRoleOut]`, `team_size_min`, `team_size_max`, `max_teams`, `max_waitlisted_teams`, `team_grace_seconds`
- `OrgActivityListItemOut`: adds `parent_activity_id`, `role_label`, `related_role_count: int = 0`, `team_size_min`, `team_size_max`, `max_teams`

---

## 5. Rollout / Merge Order

Because both services enforce `extra="forbid"`, merge in lockstep:
1. `campusly-ai-engine` first (widens strict response schemas before Core emits new fields).
2. `CAMS` second (emits enriched DTOs and executes TEAM + multi-role + `post_publish_notice` + `overrides`).
3. `cams-h5` alongside or after step 2.
4. Enable `AI_SCHEDULER_SLICE1_ENABLED=true` and `CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED=true` in lockstep (code defaults remain `False`).
