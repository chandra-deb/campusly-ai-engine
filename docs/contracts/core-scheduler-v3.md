# Core Composable Scheduled Actions Contract (`V3-S1`)

**Status:** Frozen for **V3-S-M0** (Slice 1 ONLY — unlocks **V3-S1a** `campusly-ai-engine`, **V3-S1b** `Campusly-Core`, and parallel **V3-S1-UI** `cams-h5`; Slice 2 AI routines are deferred to a future milestone).
**Companion contracts:**
- [V3 Composable Scheduler Design (Slice 1)](../specs/2026-12-27-v3-scheduler-design.md)
- [Core Command Center Contract (`V3-M2`)](core-command-center-v3-m2.md)
- [Core AI-Tools & Personal Assistant V2 Contract](core-ai-tools-v2.md)
- [AI Engine HTTP API & Messaging Metadata Contract §5.9](engine-api.md)
- [V3 Scheduler Frontend Implementation Guide (`cams-h5`)](../guides/frontend-v3-scheduler-guide.md)

**Key Invariants:**
- **Zero write scopes on AI Engine:** Every `/ai-tools/v2/*` endpoint in Core remains strictly **read-only or dry-run validate**. Core NEVER exposes an `AI -> Core` execution trigger.
- **Zero `campusly-messaging` Schema v6 changes** (`f8-verified` @ `f8afdf5`, `development` @ `c84d7e9` untouched). All deterministic `client_key` values match `^[A-Za-z0-9._-]{1,128}$` (no colons `:`), text `<= 7600` UTF-8 bytes (under Messaging's `8192`-byte cap), metadata `<= 4096` UTF-8 bytes, depth `<= 6`, no floats.
- **One append-only Core DB migration off `a9d4e7c2f510`:** (`CAMS/alembic/versions/a9d4e7c2f510_add_org_members_and_power_grants.py`) creating `scheduled_actions` and `scheduled_action_events`.
- **Strict Global Lock Order (Deadlock-Free):** Every multi-table Core transaction MUST lock:
  1. **`activities` (`id ASC`)** (all referenced activities across the operation), THEN
  2. **`scheduled_actions` (`chain_depth ASC, id ASC`)** (depth-0 parents ALWAYS lock strictly before depth-1 children; `chain_depth` is immutable once inserted!).
  Sweep claiming runs in its own TX touching ONLY `scheduled_actions` (`FOR UPDATE SKIP LOCKED`, 1 row claimed per worker iteration).
- **Zero DB TX across HTTP:** Core NEVER holds a PostgreSQL transaction open across Messaging Engine or AI Engine HTTP calls during dry-run validation, approval creation, scheduled execution, or DM notification sync.
- **Immutable Approved Payload Outside Audited Mutations:** `action_payload` is NEVER silently rewritten by background workers. It changes ONLY via explicit human-authorized `PATCH`, `reschedule`, or `resume`, which always verifies `expected_edit_rev`, increments `edit_rev`, recomputes `payload_sha256`, and writes an immutable `scheduled_action_events` row in the same TX.
- **Feature-Flagged Lockstep `extra="forbid"` Rollout:** Deploy `V3-S1a` (`campusly-ai-engine`, flag off) → `V3-S1b` (`CAMS`, flag off) → ship `V3-S1-UI` (`cams-h5` H5 + Android APK) → enable `AI_SCHEDULER_SLICE1_ENABLED` / `CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED` so older APKs never render `schedule_action` with a generic `"Approve"` button.

---

## 1. Core Database Schema (`CAMS` Append-Only Migration off `a9d4e7c2f510`)

Add two SQLModel tables (`CAMS/app/models/scheduled_action.py`, exported from `app/models/__init__.py`) via append-only Alembic migration `down_revision = "a9d4e7c2f510"`:

### 1.1 `scheduled_actions` Columns

| Column | Type | Nullable | Default / Notes |
| --- | --- | --- | --- |
| `id` | `UUID` (PK) | `NOT NULL` | `uuid4` |
| `org_id` | `Integer` | `NOT NULL` | `FK -> organizations.id ON DELETE RESTRICT` |
| `owner_user_id` | `String` | `NOT NULL` | `FK -> users.id ON DELETE RESTRICT` (approving organizer whose live permissions are re-checked at fire time) |
| `requested_by_user_id` | `String` | `NULL` | `FK -> users.id ON DELETE SET NULL` (set when created via President approval of `submit_president_request`) |
| `source_proposal_id` | `UUID` | `NULL` | Proposal that scheduled this action (for member requests, the President's `P2` proposal ID) |
| `source_revision` | `Integer` | `NULL` | Proposal revision (paired with `source_proposal_id`, `>= 1`) |
| `approval_receipt_id` | `UUID` | `NULL` | `FK -> ai_approval_receipts.id ON DELETE RESTRICT` |
| `batch_id` | `UUID` | `NULL` | Groups multiple `schedule_action` items approved in the same proposal |
| `step_index` | `SmallInteger` | `NOT NULL` | `0` (`>= 0`, deterministic order inside `batch_id`) |
| `edit_rev` | `SmallInteger` | `NOT NULL` | `1` (`>= 1`; optimistic concurrency token incremented atomically on every audited `PATCH`, `reschedule`, or `resume` mutation) |
| `action_type` | `String(64)` | `NOT NULL` | Discriminator matching the 14-action `SchedulableAction` allowlist |
| `action_payload` | `JSONB` | `NOT NULL` | Exact raw C7-hashed `SchedulableAction` dict (NEVER rebuilt via `model_dump()` with default `None`s; updated ONLY on audited `PATCH`/`reschedule`/`resume` alongside `edit_rev` + `payload_sha256`) |
| `payload_sha256` | `String(64)` | `NOT NULL` | Canonical SHA-256 hex digest (`compute_scheduled_payload_hash`, §1.5), verified via `hmac.compare_digest` before execution |
| `title` | `String(160)` | `NOT NULL` | Human-readable summary (trimmed non-blank) for DM & H5 list |
| `trigger_type` | `String(24)` | `NOT NULL` | `'at_time' \| 'relative_to_event' \| 'after_schedule'` |
| `run_at` | `TIMESTAMPTZ` | `NULL` | Logical armed UTC fire time (`NULL` while `waiting_parent`, and may stay `NULL` if cancelled directly from `waiting_parent`; **always non-null** for `pending`, `running`, `paused_stale`, `succeeded`, `failed`) |
| `next_attempt_at` | `TIMESTAMPTZ` | `NULL` | Retry backoff or `run-now` UTC timestamp (separate from `run_at`; effective claim time = `COALESCE(next_attempt_at, run_at)`). **Invariant:** ALWAYS cleared to `NULL` on TX1 claim, auto-shift, `PATCH`, `reschedule`, `resume`, `paused_stale`, and `cancel`! |
| `display_timezone` | `String(64)` | `NOT NULL` | `'Asia/Shanghai'` |
| `linked_activity_id` | `Integer` | `NULL` | Plain indexed column (NO FK). **Populated across ALL trigger types** whenever the trigger OR inner action references an activity (`activity_id` / `linked_activity_id`) so `idx_sa_linked_activity` finds every affected row! |
| `linked_session_id` | `Integer` | `NULL` | Plain indexed column (NO FK). **Populated across ALL trigger types** whenever the trigger OR inner action references a session (`session_id`) so `delete_session` pauses anchored/session-targeting rows cleanly without FK traps! |
| `relative_anchor` | `String(24)` | `NULL` | `'activity_start' \| 'activity_end' \| 'session_start' \| 'session_end' \| 'registration_open' \| 'registration_close'` |
| `offset_minutes` | `Integer` | `NULL` | `-43200..43200` (±30 days); non-null iff `trigger_type == 'relative_to_event'` |
| `depends_on_schedule_id` | `UUID` | `NULL` | Self-FK `scheduled_actions.id ON DELETE RESTRICT`; non-null iff `trigger_type == 'after_schedule'` (depth-1 intra-bundle parent; **immutable** after insert!) |
| `delay_minutes` | `Integer` | `NOT NULL` | `0` (`0..10080`; used when `trigger_type == 'after_schedule'`) |
| `chain_depth` | `SmallInteger` | `NOT NULL` | `0` (`0` for root steps, `1` for `after_schedule` children; **immutable** after insert!) |
| `expected_activity_version` | `String(64)` | `NULL` | Mirrors `action_payload["expected_version"]` (`act-<16hex>`) for the 4 versioned actions (`publish_activity`, `update_activity`, `add_session`, `update_session`); kept in lockstep on `resume` |
| `expected_facts_version` | `String(64)` | `NULL` | Mirrors `action_payload["expected_facts_version"]` (`facts-<16hex>`) for activity-linked `post_group_notice` (§1.4); kept in lockstep on `resume` |
| `stale_policy` | `String(24)` | `NOT NULL` | `'pause_on_change' \| 'auto_shift_only'` (`pause_on_change` mandatory for versioned actions & activity-linked notices) |
| `status` | `String(24)` | `NOT NULL` | `'waiting_parent' \| 'pending' \| 'running' \| 'paused_stale' \| 'succeeded' \| 'failed' \| 'cancelled'` |
| `pause_reason` | `String(64)` | `NULL` | Non-null iff `status == 'paused_stale'` (`'activity_changed' \| 'activity_facts_changed' \| 'anchor_session_deleted' \| 'trigger_time_passed'`) |
| `attempts` | `SmallInteger` | `NOT NULL` | `0` (`0..10`) |
| `max_attempts` | `SmallInteger` | `NOT NULL` | `4` (`1..10`) |
| `lease_token` | `UUID` | `NULL` | Fencing UUID set iff `status == 'running'` |
| `leased_until` | `TIMESTAMPTZ` | `NULL` | Lease expiry UTC timestamp set iff `status == 'running'` |
| `delivery_progress` | `JSONB` | `NOT NULL` | `'{}'::jsonb` — internal crash/retry state (NEVER returned in H5 responses!): `delivered_cids[]`, `saved_kb_gids[]`, `db_committed`, `group_created`, `group_conversation_id` |
| `execution_result` | `JSONB` | `NULL` | Serialized `ProposalExecutionResultOut` on terminal completion |
| `error_code` | `String(64)` | `NULL` | Machine-readable error, warning (`group_create_failed`), or cancel code |
| `error_message` | `String(500)` | `NULL` | Plain-English explanation surfaced in DM & H5 |
| `executed_at` | `TIMESTAMPTZ` | `NULL` | Timestamp when action reached `'succeeded'` or `'failed'` |
| `cancelled_at` | `TIMESTAMPTZ` | `NULL` | Timestamp when action reached `'cancelled'` |
| `cancelled_by_user_id` | `String` | `NULL` | `FK -> users.id ON DELETE SET NULL` (`NULL` for system/cascade cancel) |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL` | `now()` |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL` | `now()` |

### 1.2 `scheduled_action_events` Table (Append-Only Audit Trail + Poison-Safe DM Outbox)

Every lifecycle transition writes an immutable event row in the **same DB TX** as the state change (zero collapsed notifications, full audit trail, and per-event backoff so one poison row never starves other alerts):

| Column | Type | Nullable | Notes |
| --- | --- | --- | --- |
| `id` | `UUID` (PK) | `NOT NULL` | `uuid4` |
| `scheduled_action_id` | `UUID` | `NOT NULL` | `FK -> scheduled_actions.id ON DELETE CASCADE` |
| `recipient_user_id` | `String` | `NOT NULL` | `FK -> users.id ON DELETE RESTRICT` (normally `owner_user_id`; an additional **informational-only** event row is written for `requested_by_user_id` when a member-requested schedule pauses/succeeds/fails/auto-cancels — with `suggestions: []` and omitting `scheduled_action_id` on notification dispatch so non-owner requesters never receive owner-only Resume/Cancel chips or owner-scoped `scheduled.vue` deep-links) |
| `event_type` | `String(32)` | `NOT NULL` | `'created' \| 'rescheduled' \| 'edited' \| 'paused_stale' \| 'resumed' \| 'attempted' \| 'succeeded' \| 'failed' \| 'cancelled'` |
| `actor_user_id` | `String` | `NULL` | Human user who performed the action (`NULL` for worker/system transitions) |
| `edit_rev` | `SmallInteger` | `NOT NULL` | Snapshot of `scheduled_actions.edit_rev` at event time |
| `from_status` | `String(24)` | `NULL` | Prior status (`NULL` on `'created'`) |
| `to_status` | `String(24)` | `NOT NULL` | New status |
| `detail` | `JSONB` | `NOT NULL` | Immutable event-time snapshot (`headline` <=80 chars, `body` <=800 chars, `severity` in `info\|success\|warning\|error`, `suggestions` <=4 `{label<=80, message<=240}`, `error_code`, `pause_reason`, diff summary — pre-truncated on insert so AI Engine never 422-loops!) |
| `notify_dm` | `Boolean` | `NOT NULL` | `True` for `paused_stale`, `succeeded`, `failed`, and system auto-cancels; `False` for `created`/`rescheduled`/`edited`/`resumed`/`attempted`/manual self-cancel |
| `dm_notify_attempts` | `SmallInteger` | `NOT NULL` | `0` (`0..10`; incremented on failed Core→AI delivery attempts) |
| `dm_next_attempt_at` | `TIMESTAMPTZ` | `NULL` | Backoff timestamp (`30s, 120s, 300s, 900s, ...`) after transient Core→AI failures |
| `dm_last_error` | `String(200)` | `NULL` | Truncated last delivery error for observability |
| `dm_notified_at` | `TIMESTAMPTZ` | `NULL` | Set to `statement_timestamp()` once `Core -> AI` `POST /v1/personal-dms/{recipient_user_id}/notifications` returns `200`/`202` |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL` | `now()` |

### 1.3 Check Constraints & Indexes

- **On `scheduled_actions`:**
  - `ck_sa_trigger_type`: `trigger_type IN ('at_time', 'relative_to_event', 'after_schedule')`
  - `ck_sa_status`: `status IN ('waiting_parent', 'pending', 'running', 'paused_stale', 'succeeded', 'failed', 'cancelled')`
  - `ck_sa_stale_policy`: `stale_policy IN ('pause_on_change', 'auto_shift_only')`
  - `ck_sa_edit_rev`: `edit_rev >= 1`
  - `ck_sa_source_revision_pair`: `(source_proposal_id IS NULL AND source_revision IS NULL) OR (source_proposal_id IS NOT NULL AND source_revision >= 1)`
  - `ck_sa_payload_sha256`: `payload_sha256 ~ '^[0-9a-f]{64}$'`
  - `ck_sa_lease_pair`: `(lease_token IS NULL) = (leased_until IS NULL)` AND `(status = 'running') = (lease_token IS NOT NULL)`
  - `ck_sa_waiting_parent_run_at`: `(status = 'waiting_parent' AND trigger_type = 'after_schedule' AND run_at IS NULL AND next_attempt_at IS NULL) OR (status != 'waiting_parent')`
  - `ck_sa_non_waiting_run_at`: `status IN ('waiting_parent', 'cancelled') OR run_at IS NOT NULL`
  - `ck_sa_pause_reason_pair`: `(status = 'paused_stale') = (pause_reason IS NOT NULL)`
  - `ck_sa_relative_fields`: `(trigger_type = 'relative_to_event' AND linked_activity_id IS NOT NULL AND relative_anchor IS NOT NULL AND offset_minutes BETWEEN -43200 AND 43200) OR (trigger_type != 'relative_to_event' AND relative_anchor IS NULL AND offset_minutes IS NULL)`
  - `ck_sa_relative_session_anchor`: `(relative_anchor IN ('session_start', 'session_end') AND linked_session_id IS NOT NULL) OR (relative_anchor IS NULL OR relative_anchor NOT IN ('session_start', 'session_end'))`
  - `ck_sa_after_schedule_fields`: `(trigger_type = 'after_schedule' AND depends_on_schedule_id IS NOT NULL AND depends_on_schedule_id != id AND chain_depth = 1 AND delay_minutes BETWEEN 0 AND 10080) OR (trigger_type != 'after_schedule' AND depends_on_schedule_id IS NULL AND chain_depth = 0 AND delay_minutes = 0)`
  - `ck_sa_cancelled_at`: `(status = 'cancelled') = (cancelled_at IS NOT NULL)`
  - `ck_sa_attempts_bounds`: `attempts BETWEEN 0 AND max_attempts AND max_attempts BETWEEN 1 AND 10`
- **Indexes on `scheduled_actions`:**
  - `idx_sa_due`: `(COALESCE(next_attempt_at, run_at), id) WHERE status = 'pending'`
  - `idx_sa_expired_lease`: `(leased_until, id) WHERE status = 'running'`
  - `idx_sa_owner_org_active`: `(owner_user_id, org_id, run_at) WHERE status IN ('waiting_parent', 'pending', 'running', 'paused_stale')`
  - `idx_sa_linked_activity`: `(linked_activity_id, chain_depth, id) WHERE linked_activity_id IS NOT NULL AND status IN ('waiting_parent', 'pending', 'paused_stale')`
  - `idx_sa_parent_waiting`: `(depends_on_schedule_id, id) WHERE depends_on_schedule_id IS NOT NULL AND status = 'waiting_parent'`
  - `idx_sa_terminal_retention`: `(updated_at, chain_depth, id) WHERE status IN ('succeeded', 'failed', 'cancelled')`
  - `uq_sa_proposal_step`: `UNIQUE (source_proposal_id, source_revision, step_index) WHERE source_proposal_id IS NOT NULL`
- **Indexes on `scheduled_action_events`:**
  - `idx_sae_action_created`: `(scheduled_action_id, created_at DESC)`
  - `idx_sae_unsent_dm`: `(COALESCE(dm_next_attempt_at, created_at), id) WHERE notify_dm = TRUE AND dm_notified_at IS NULL AND dm_notify_attempts < 10`

### 1.4 Shared Activity Facts Hash (`compute_activity_facts_version` — `facts-<16hex>`)

Existing `build_public_activity` (`CAMS/app/services/ai_tools_service.py:104-238`) returns `None` for non-public activities (`DRAFT`/`CANCELLED`/`ARCHIVED`) AND includes volatile fields (`status`, `remaining_spots`, `waitlist_length`), making `pub-<16hex>` unsuitable for scheduled notice staleness.

**V3-S1b** adds **`compute_activity_facts_version(activity, sessions) -> str`** in `CAMS/app/schemas/ai_tools_v2.py` right alongside `compute_activity_version` (`:233-297`):
- Returns **`"facts-" + sha256(canonical_json).hexdigest()[:16]`** using `json.dumps(..., sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)`.
- Works identically on **`DRAFT`, `PUBLISHED`, `ACTIVE`, `COMPLETED`** activities.
- Hashes ONLY stable organizer-facing public content & schedule facts:
  `{ id, org_id, title, description, category, type, entry_mode, registration_open, registration_close, start_date, end_date, sessions: [{ id, session_number, session_date, location, start_time, end_time, status }] }` (ISO-8601 UTC timestamps, enum `.value`, sessions sorted by `(id or 0, session_number)`).
- Explicitly **EXCLUDES** `status`, `updated_at`, `published_at`, `remaining_spots`, `waitlist_length`, `max_participants`, `reviewer_emails`, `questionnaire_schema`, `priority_*` — so student signups, reviewer updates, and `DRAFT -> PUBLISHED` transitions NEVER alter `facts-*`, while editing venue, title, description, dates, or session times/deletions ALWAYS triggers `paused_stale(activity_facts_changed)`.
- **Read & Hydration Exposure (Lockstep `CAMS` + `campusly-ai-engine`):**
  - `OrganizerActivityDetailOut.facts_version: str` (`CAMS/app/schemas/ai_tools_v2.py:1408`) & `OrganizerActivityDetail.facts_version: str` (`campusly-ai-engine/src/campusly_ai/core/v2_models.py:1487`) — returned by `GET /ai-tools/v2/activities/{activity_id}`!
  - `HydratedActivityOut.facts_version: Optional[str] = None` (`CAMS` `:1545-1551`, always populated on fresh validate) & `HydratedActivity.facts_version: str | None = None` (`campusly-ai-engine`).
  - `ValidateProposalOut.expected_facts_versions: dict[str, str] = Field(default_factory=dict)` (`CAMS`) & `ValidateProposalResult.expected_facts_versions: dict[str, str] = Field(default_factory=dict)` (`campusly-ai-engine` `core/v2_models.py:1682`, keyed by `str(activity_id)`, parallel to `expected_versions`).

### 1.5 Canonical Payload Hash Helper (`compute_scheduled_payload_hash`)

Add **`compute_scheduled_payload_hash(action_payload: Mapping[str, Any]) -> str`** in `CAMS/app/schemas/ai_tools_v2.py` using the exact same canonical JSON encoder as `compute_proposal_content_hash` (`:211-219`):
```python
canonical = json.dumps(
    action_payload,
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=False,
    allow_nan=False,
).encode("utf-8")
return hashlib.sha256(canonical).hexdigest()
```
Verify with a real-PostgreSQL JSONB round-trip test that `compute_scheduled_payload_hash(loaded_row.action_payload) == loaded_row.payload_sha256` across integers, booleans, Unicode, nested dicts, and lists.

---

## 2. Trigger Models, `SchedulableAction` Union & New `V2Action`s (`extra="forbid"`)

All schemas below live in lockstep in `CAMS/app/schemas/ai_tools_v2.py` and `campusly-ai-engine/src/campusly_ai/core/v2_models.py` with `ConfigDict(extra="forbid")`.

### 2.1 Trigger Discriminated Union (`ScheduleTrigger`)

```python
class AtTimeTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["at_time"]
    run_at: datetime  # aware UTC; >= now + 60s and <= now + 365d at dry-run AND approval


class RelativeToEventTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["relative_to_event"]
    activity_id: int = Field(..., ge=1)
    session_id: Optional[int] = Field(default=None, ge=1)
    anchor: Literal[
        "activity_start",
        "activity_end",
        "session_start",
        "session_end",
        "registration_open",
        "registration_close",
    ]
    offset_minutes: int = Field(..., ge=-43200, le=43200)
    expected_resolved_run_at: datetime  # aware UTC shown on Proposal Card; bound into C7 hash!


class AfterScheduleTrigger(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["after_schedule"]
    depends_on_ref: str = Field(
        ..., pattern=r"^[a-z0-9_-]{1,32}$"
    )  # earlier root step in same bundle
    delay_minutes: int = Field(default=0, ge=0, le=10080)
```
- **Both dry-run AND approval-time enforcement (re-checked inside locked TX!):**
  - `AtTimeTrigger`: `now + 60s <= run_at <= now + 365 days` (`409 schedule_time_passed` if elapsed before Approve).
  - `RelativeToEventTrigger`: `session_id` required iff `anchor in ("session_start", "session_end")`. If the inner action also targets an `activity_id` (or `linked_activity_id`), `trigger.activity_id` MUST equal it (`422 activity_mismatch`). Core resolves live `anchor_ts` from `Activity`/`ActivitySession` (`anchor_timestamp_unset` if null), computes `resolved_run_at = anchor_ts + offset_minutes`, requires `now + 60s <= resolved_run_at <= now + 365d`, AND at approval verifies `abs((resolved_run_at - expected_resolved_run_at).total_seconds()) <= 60` (`409 stale_schedule_time` on drift!).
  - `AfterScheduleTrigger`: `depends_on_ref` MUST reference an earlier root step (`parent_idx < current_idx`, `parent.trigger.type != "after_schedule"`, enforcing max `chain_depth == 1` and max `5` children per parent!).
  - **TEAM-mode exclusion:** Any `schedule_action` targeting or anchored on a `registration_mode == 'TEAM'` activity is rejected at BOTH dry-run AND approval with `code="team_mode_unsupported"` *(note: existing immediate `PublishActivityAction` at `personal_assistant_executor.py:4150-4158` raises `validation_failed`; the new `schedule_action` path explicitly emits `team_mode_unsupported` consistently in both dry-run and approval)*.

### 2.2 `SchedulableAction` Union (14 Operational Actions)

- **`SchedulablePostGroupNoticeAction`** (`type: Literal["post_group_notice"]`): dedicated model validated and executed directly by the scheduled executor (do NOT pass to `PostGroupNoticeAction`, which forbids the 3 extra fields!):
  - `conversation_ids: list[str]` (`0..10` distinct UUIDs; `len(conversation_ids) + (1 if include_parent_created_group else 0)` MUST be `1..10`)
  - `title?`, `text`, `save_as_knowledge`, `knowledge_topic?`, `knowledge_statement?`, `knowledge_activity_id?` (exact same UTF-8 byte & companion-field validators as `PostGroupNoticeAction`)
  - `linked_activity_id: Optional[int] = Field(default=None, ge=1)` — optional activity whose `facts-<16hex>` snapshot guards against venue/time staleness (auto-required to match `trigger.activity_id` when `trigger.type == "relative_to_event"`, and auto-required to match parent `publish_activity.activity_id` when `include_parent_created_group == True`).
  - `expected_facts_version: Optional[str] = Field(default=None, max_length=64)` — **required whenever `linked_activity_id IS NOT NULL`** (`^facts-[0-9a-f]{16}$`); bound into the C7 hash and verified against live `compute_activity_facts_version(act, sessions)` at BOTH dry-run AND approval (`409 stale_activity` on mismatch!).
  - `include_parent_created_group: bool = False` — allowed ONLY when `trigger.type == "after_schedule"`, referenced parent is `publish_activity(create_group=True)`, AND `settings.MESSAGING_ENABLED == True`.
- **Plus 13 existing action models:**
  `PublishActivityAction`, `UpdateActivityAction`, `AddSessionAction`, `UpdateSessionAction`, `CreateAttendanceWindowAction`, `ExtendAttendanceWindowAction`, `ActivateAttendanceWindowAction`, `DeactivateAttendanceWindowAction`, `AssignSessionVolunteersAction`, `RemoveSessionVolunteerAction`, `AddGroupKnowledgeAction`, `UpdateGroupKnowledgeAction`, `RemoveGroupKnowledgeAction`.
  - **Versioned approval-time check:** For all 4 versioned actions (`publish_activity`, `update_activity`, `add_session`, `update_session`), Core verifies `action.expected_version == compute_activity_version(act, sessions)` at BOTH dry-run AND approval (`409 stale_activity` on drift!).
  - **Attendance window guardrails:** `CreateAttendanceWindowAction(is_live=False)` (fixed `opens_at`/`closes_at`) is rejected under `relative_to_event` triggers (`fixed_window_relative_unsupported` — create a fixed window immediately, or use `is_live=True` + `duration_minutes` for relative event-day triggers). `extend`/`activate`/`deactivate` target an existing `window_id` verified at dry-run and approval.
  - **CRITICAL Recursive `exclude_unset=True` Serialization Rule (C7 Hash Integrity!):**
    - `campusly-ai-engine` `serialize_v2_action` (`src/campusly_ai/core/v2_models.py:1203-1223`) MUST recursively serialize nested `ScheduleActionAction.action` using `exclude_unset=True` whenever the inner action is `UpdateActivityAction` (for `patch`) or `UpdateGroupKnowledgeAction` — AND apply `exclude_unset=True` to top-level `ResumeScheduledActionAction` (and `ScheduleActionRequestPayload` inner action when wrapped in `submit_president_request`)!
    - Core persists the exact raw C7-hashed inner `action` dict directly into `scheduled_actions.action_payload` without re-dumping through `model_dump()`.

### 2.3 Slice 1 New `V2Action`s (4 Actions + 1 Member-Request Inner Variant)

All use `allowed_variants = ["execute"]`, `preferred_variant = "execute"`.

| `type` | Required Authority | Payload (`extra="forbid"`) |
| --- | --- | --- |
| `schedule_action` | Same authority as `action` (plus live Messaging `manager` for `post_group_notice`, live `can_manage_assistant` for `*_group_knowledge`) | `step_ref?: str` (`^[a-z0-9_-]{1,32}$`, unique in bundle); `title: str` (trimmed `1..160`); `trigger: ScheduleTrigger`; `action: SchedulableAction`; `stale_policy?: Literal["pause_on_change", "auto_shift_only"]` (`auto_shift_only` is REJECTED with `422` for the 4 versioned actions AND for `post_group_notice` with `linked_activity_id`; defaults to `pause_on_change` for those and `auto_shift_only` for text-free relative window/volunteer/knowledge actions) |
| `reschedule_scheduled_action` | **Owner-only** (`owner_user_id == caller.id`) + live authority of inner action | `scheduled_action_id: str` (UUID); `expected_edit_rev: int` (`>= 1`, `409 stale_scheduled_action` on mismatch); optional `trigger?: AtTimeTrigger \| RelativeToEventTrigger`, `delay_minutes?: int` (`0..10080`), `updated_notice_title?: str`, `updated_notice_text?: str`. At least one mutation field must be provided, and `trigger` and `delay_minutes` are mutually exclusive (exact schema parity with H5 `PATCH`; follows shared write-set §4.1.1!). |
| `cancel_scheduled_action` | **Owner-only** (`owner_user_id == caller.id`) | `scheduled_action_id: str` (UUID); `expected_edit_rev: int` (`>= 1`); valid on `waiting_parent`, `pending`, `paused_stale` (idempotent on `cancelled`). Always cascade-cancels all `waiting_parent` children atomically! |
| `resume_scheduled_action` | **Owner-only** (`owner_user_id == caller.id`) + live authority of inner action | `scheduled_action_id: str` (UUID); `expected_edit_rev: int` (`>= 1`); valid **ONLY** on `status == 'paused_stale'`. Optional `trigger?: AtTimeTrigger \| RelativeToEventTrigger` (required if current `run_at <= now + 60s` OR `pause_reason in ('trigger_time_passed', 'anchor_session_deleted')`), `updated_notice_title?: str`, `updated_notice_text?: str` (follows shared write-set §4.1.1!). Refreshes `expected_activity_version` + `action_payload["expected_version"]` (or `expected_facts_version` + `action_payload["expected_facts_version"]`), clears `pause_reason = NULL` and `next_attempt_at = NULL`, always resets `attempts = 0` (`delivery_progress` already prevents duplicate sends!), increments `edit_rev`, recomputes `payload_sha256`, logs `resumed` event, and moves `paused_stale -> pending`. |

- **5th `MemberRequestInnerAction` variant on `submit_president_request`:**
  - `ScheduleActionRequestPayload { type: "schedule_action", title: str, trigger: AtTimeTrigger | RelativeToEventTrigger, action: PublishActivityRequestPayload | SchedulablePostNoticeRequestPayload }` (where `SchedulablePostNoticeRequestPayload` includes optional `linked_activity_id` + required `expected_facts_version` when linked).
  - **Wiring requirements across Core & AI Engine:**
    - Core Phase A (`personal_assistant_executor.py:2727-2995`): translate `ScheduleActionRequestPayload -> ScheduleActionAction` and validate *as the Real President* (including time window, `expected_version`/`expected_facts_version`, and live Messaging role).
    - Core Step 2c (`personal_assistant_executor.py:6571-6620`): build the President's `P2` card with canonicalized `ScheduleActionAction` (preserving recursive `exclude_unset` parity) and `origin="member_request"`.
    - Core `_overlay_revocation_on_proposal` (`personal_assistant_service.py:380-431`): inspect inner `publish_activity` (`activity.publish`) / `post_group_notice` (`group_notice.send`) power so already-authorized / revoked overlays match V3-M2 behavior.
    - Core `decide_proposal` (`personal_assistant_service.py:1130-1162`): pass `requested_by_user_id = begin_data.requested_by_user_id` into `execute_approved_proposal`, which sets `scheduled_actions.owner_user_id = president.id`, `requested_by_user_id = member.id`, `source_proposal_id = P2.id`, `source_revision = P2.revision`.
    - When the scheduled action later pauses, succeeds, fails, or auto-cancels, Core writes a full actionable `scheduled_action_events` DM notification row for `owner_user_id` (President) AND an **informational-only** `scheduled_action_events` row for `requested_by_user_id` (member, with `suggestions: []` and `scheduled_action_id` omitted on dispatch so the non-owner never receives owner-only Resume/Cancel chips or owner-scoped `scheduled.vue` deep-links).

### 2.4 Bundle Composition Rules (`ValidateProposalInput._validate_bundle_composition` & `canonicalize_v2_actions`)

Enforced identically in `CAMS/app/schemas/ai_tools_v2.py:1515-1533` (`ValidateProposalInput._validate_bundle_composition`) and `campusly-ai-engine/src/campusly_ai/core/v2_models.py:1226-1253` (`canonicalize_v2_actions`). Add **2 mutually exclusive scheduler bundle categories** (explicitly excluded from `core_db` and `external_group_ops` so they NEVER mix):

1. **Schedule Creation Bundle (`1..10`):** Only `schedule_action` items (same `org_id`).
   - At most **1 versioned Core mutation** (`publish_activity`, `update_activity`, `add_session`, `update_session`) per `activity_id` in the bundle (`duplicate_activity_mutation_in_bundle` — prevents self-invalidating `act-*` chains!).
   - An activity-linked `post_group_notice` (`linked_activity_id == X`) with `after_schedule` MUST NOT depend on a fact-mutating parent (`update_activity`, `add_session`, `update_session`) targeting the same `activity_id == X` (`cannot_chain_notice_after_fact_mutation`); chaining after `publish_activity` on `X` IS allowed because `DRAFT -> PUBLISHED` preserves `facts-*` identically!
   - **Distinct Messaging target cap `<= 10` across the whole bundle** (`bundle_target_limit_exceeded` across deduplicated `conversation_ids` + `group_id`s). When the bundle contains any `post_group_notice` or `*_group_knowledge` step, `PersonalAssistantService.decide_proposal` runs **Step 1.5 (Phase B live Messaging pre-flight OUTSIDE any DB TX)** using `self._engine` across those `<= 10` deduplicated targets (matching V3-M2's zero-side-effect pattern: permanent role loss or transient Messaging 503 fails cleanly before opening the creation DB TX!).
   - Committed atomically in **one Core DB TX** after Step 1.5 passes: `pg_advisory_xact_lock(hashtext('sched:' || org_id || ':' || owner_user_id))` → lock all referenced `activities (id ASC FOR UPDATE)` → re-verify live versions/times and inclusive cap **`existing_active + len(new_bundle_rows) <= 25`** (`schedule_limit_reached`) → insert root rows (`chain_depth = 0`) then child rows (`chain_depth = 1`) + `created` events + `AIApprovalReceipt`! (If a failed receipt is recorded, zero `scheduled_actions` rows are inserted.)
2. **Schedule Management Bundle (`1..10`):** Only `reschedule_scheduled_action`, `cancel_scheduled_action`, `resume_scheduled_action` (pure Core DB TX, atomic).
   - Every `scheduled_action_id` in the bundle MUST be **distinct** (`duplicate_schedule_target`).
   - Cannot cancel a parent (`chain_depth = 0`) while rescheduling/resuming its child (`chain_depth = 1`) in the same bundle (`conflicting_schedule_bundle`).

---

## 3. Additive DTOs & Exact Schemas (Lockstep `extra="forbid"`)

1. **`OrganizerActivityDetailOut` (`CAMS`) / `OrganizerActivityDetail` (`campusly-ai-engine`):** add `facts_version: str` (`facts-<16hex>`).
2. **`HydratedActivityOut` (`CAMS`) / `HydratedActivity` (`campusly-ai-engine`):** add `facts_version: Optional[str] = None`.
3. **`ValidateProposalOut` (`CAMS`) / `ValidateProposalResult` (`campusly-ai-engine` `core/v2_models.py:1682`):** add `expected_facts_versions: dict[str, str] = Field(default_factory=dict)`.
4. **`HydratedScheduledActionOut` & `HydratedEntitiesOut.scheduled_actions: list[HydratedScheduledActionOut] = []`:**
   ```python
   class HydratedScheduledActionOut(BaseModel):
       model_config = ConfigDict(extra="forbid")
       id: str
       title: str
       edit_rev: int
       action_type: str
       status: ScheduledActionStatus
       trigger_type: Literal["at_time", "relative_to_event", "after_schedule"]
       run_at: Optional[datetime] = None
       run_at_local_label: Optional[str] = None
       linked_activity_id: Optional[int] = None
       pause_reason: Optional[str] = None
   ```
5. **`ProposalExecutionResultOut`:** add `scheduled_action_ids: list[str] = []`, `cancelled_scheduled_action_ids: list[str] = []`, `resumed_scheduled_action_ids: list[str] = []`.
6. **Scheduled Action Read & H5 DTOs (`CAMS` + `campusly-ai-engine` + `cams-h5`):**
   - `ScheduledActionSummaryOut` (used in `GET /ai-tools/v2/orgs/{org_id}/scheduled-actions` and `GET /api/messaging/assistant/scheduled-actions` list items):
     `{ id, org_id, org_name, title, edit_rev, action_type, action_payload, trigger_type, run_at, run_at_local_label, display_timezone, linked_activity_id, linked_activity_title, linked_session_id, relative_anchor, offset_minutes, depends_on_schedule_id, depends_on_title, delay_minutes, stale_policy, status, pause_reason, attempts, max_attempts, execution_result, error_code, error_message, executed_at, cancelled_at, created_at }` *(note: `delivery_progress` is strictly internal and omitted!)*.
   - `ScheduledActionEventOut`: `{ id, event_type, edit_rev, from_status, to_status, detail, created_at }`.
   - `ScheduledActionDetailOut(ScheduledActionSummaryOut)`: adds `events: list[ScheduledActionEventOut] = []` (used in single-item `GET .../{id}` and mutation responses).
   - `ScheduledActionsListOut`: `{ items: list[ScheduledActionSummaryOut], total: int }`.

---

## 4. Core Scheduler Execution Engine, State Machine & Atomic Hooks (`CAMS`)

### 4.1 Legal State Transitions & Explicit Write-Sets (`scheduled_actions`)

```text
  (create: after_schedule) ──► waiting_parent ──(parent succeeded)──► pending (run_at = now + delay_minutes)
  (create: at_time / rel)  ─────────────────────────────────────────► pending
  waiting_parent ──(parent failed/cancelled OR user cancel OR activity cancelled)──► cancelled
  pending        ──(activity/facts edit OR session deleted OR past trigger)────────► paused_stale
  paused_stale   ──(organizer resume, expected_edit_rev)───────────────────────────► pending
  paused_stale   ──(user cancel OR activity cancelled)─────────────────────────────► cancelled
  pending        ──(user cancel OR activity cancelled)─────────────────────────────► cancelled
  pending        ──(TX1 claim, lease 90s)──────────────────────────────────────────► running
  running        ──(activity/facts drift caught in TX2/2a)─────────────────────────► paused_stale
  running        ──(activity cancelled caught in TX2/2a)───────────────────────────► cancelled
  running        ──(transient error & attempts < max_attempts)─────────────────────► pending (next_attempt_at backoff)
  running        ──(succeeded OR partial-group >=1 delivered)──────────────────────► succeeded
  running        ──(terminal error OR attempts >= max_attempts)────────────────────► failed
```

**Mandatory write-set invariants on every transition:**
- **Entering `running`:** `lease_token = uuid4()`, `leased_until = now + 90s`, `attempts += 1`, `next_attempt_at = NULL`.
- **Leaving `running` (any target):** `lease_token = NULL`, `leased_until = NULL`.
- **Entering `succeeded` or `failed` (any path — TX1, TX2, or TX3):** `executed_at = now`, `lease_token = NULL`, `leased_until = NULL`, `next_attempt_at = NULL`, and populated `execution_result` whenever any DB/external side effect succeeded (including `db_committed` warning and partial-delivery outcomes).
- **Entering `paused_stale`:** non-null `pause_reason`, `next_attempt_at = NULL` (note: `waiting_parent` rows are NOT moved to `paused_stale` — they stay `waiting_parent` until their parent arms them or cancels them, guaranteeing `run_at IS NOT NULL` on every `paused_stale` row!).
- **Leaving `paused_stale` (`-> pending` or `-> cancelled`):** `pause_reason = NULL`, `next_attempt_at = NULL`.
- **Entering `cancelled` (any source):** `cancelled_at = now`, `lease_token = NULL`, `leased_until = NULL`, `pause_reason = NULL`, `next_attempt_at = NULL`.
- **Any `run_at` change (auto-shift, `PATCH`, `reschedule`, `resume`):** `next_attempt_at = NULL`.
- **`run-now` (`202 Accepted`):** valid ONLY on `status == 'pending'` (never directly on `paused_stale` — organizer must `resume` first!).

#### 4.1.1 Shared Trigger & Notice Mutation Write-Set (`PATCH`, `reschedule_scheduled_action`, `resume_scheduled_action`)
All three audited mutation entrypoints execute under lock order `activities (id ASC) -> scheduled_actions (chain_depth ASC, id ASC)`, verify `row.edit_rev == expected_edit_rev` (`409 stale_scheduled_action`) and live inner-action authority, and apply this exact write-set:
1. **Root rows (`chain_depth == 0`, `trigger_type IN ('at_time', 'relative_to_event')`) when `trigger` is supplied:**
   - Re-validate full trigger bounds (`now + 60s <= resolved_run_at <= now + 365d`), `session_id` iff session anchor, `expected_resolved_run_at` tolerance `<= 60s`, and `trigger.activity_id == row.linked_activity_id` (`422 activity_mismatch`) whenever the action already has a `linked_activity_id`.
   - If `trigger` is `AtTimeTrigger`: set `trigger_type = 'at_time'`, `run_at = trigger.run_at`, `relative_anchor = NULL`, `offset_minutes = NULL`, and keep `linked_activity_id`/`linked_session_id` derived strictly from the inner action (clearing `linked_session_id` only if it came solely from the old session anchor and not the inner action).
   - If `trigger` is `RelativeToEventTrigger`: set `trigger_type = 'relative_to_event'`, `run_at = resolved_run_at`, `relative_anchor = trigger.anchor`, `offset_minutes = trigger.offset_minutes`, `linked_activity_id = trigger.activity_id`, `linked_session_id = trigger.session_id` (if session anchor, else inner action's `session_id` or `NULL`). If an unlinked `post_group_notice` (`linked_activity_id IS NULL`) switches from `at_time` to `relative_to_event`, also set `expected_facts_version = live_facts_version`, write `linked_activity_id` and `expected_facts_version` into `action_payload`, and set `stale_policy = 'pause_on_change'`.
2. **Chained rows (`chain_depth == 1`, `trigger_type == 'after_schedule'`):**
   - While `status == 'waiting_parent'` (`PATCH` / `reschedule`): reject `trigger` (`422`); allow `delay_minutes` (`0..10080`) and/or notice text while preserving `trigger_type = 'after_schedule'`, `depends_on_schedule_id`, `chain_depth = 1`, `run_at = NULL`.
   - While `status IN ('pending', 'paused_stale')` (already armed): reject `delay_minutes` and `RelativeToEventTrigger` (`422`); allow `AtTimeTrigger` (`now + 60s <= run_at <= now + 365d`) and update **ONLY `run_at = trigger.run_at`**, strictly preserving `trigger_type = 'after_schedule'`, `depends_on_schedule_id`, `chain_depth = 1`, `delay_minutes` (satisfying `ck_sa_after_schedule_fields`).
3. **Notice text updates (`updated_notice_title` / `updated_notice_text`):**
   - Allowed ONLY when `action_type == 'post_group_notice'` (`422 invalid_patch_for_action` otherwise), rejected with `409 delivery_already_started` if `delivery_progress` is non-empty. Validate with full `PostGroupNoticeAction` UTF-8 bounds (`title <= 120 chars / 360 B`, `text 1..2000`, formatted wire `<= 7600 B`) and write updated `title` / `text` directly into `action_payload` **before** recomputing `payload_sha256`!
4. **Finalize mutation:** clear `next_attempt_at = NULL`, recompute `payload_sha256 = compute_scheduled_payload_hash(action_payload)`, increment `edit_rev += 1`, and insert the immutable `scheduled_action_events` row (`rescheduled` / `edited` / `resumed`) in the same TX!

### 4.2 Executor Refactor, Atomic TX2 Finalize & 1-Row Deadlock-Free Sweep (`sweep_due_scheduled_actions`)

Registered on `AsyncIOScheduler` in `CAMS/app/main.py` (`IntervalTrigger(seconds=settings.AI_SCHEDULED_ACTION_SWEEP_INTERVAL_SECONDS)`, default `15s`, `max_instances=1`, `coalesce=True`, `jitter=3`).

1. **Mandatory Refactor (Highest-Risk V3-S1b Item — Requires Immediate-Bundle Parity Tests!):**
   - Extract from `execute_approved_proposal` (`personal_assistant_executor.py:3603-5182`):
     - `execute_single_core_db_action_in_tx(session, actor, org_id, action, pre_versions, *, exclude_schedule_id=None) -> (result_delta, post_commit_effects)` — preserving 100% immediate-bundle atomicity (verified by parity regression tests!).
     - `execute_single_external_action(engine_client, ai_client, caller, org_id, action, *, client_key_prefix, delivery_progress) -> ExternalExecOutcome` (using `SchedulablePostGroupNoticeAction` directly for notices!).
   - Split `PersonalAssistantService._run_post_commit_effects` (`personal_assistant_service.py:738-900`) into:
     - `run_live_updated_post_effects(effect)` (Redis cache warm, V1 `notify_activity_updated`, priority/block rescheduling) — called after TX 2 for scheduled `update_activity`/`add_session`/`update_session`!
     - `run_publish_non_group_effects(effect)` (attendance/waitlist/priority/block reminders, Redis cache warm, V1 `notify_activity_updated`, best-effort `notify_activity_published_background` push) — called **once after final `succeeded` commit** (TX 2 when `create_group=False`, or TX 3 when `create_group=True`), so `create_group` retries NEVER re-send the all-students push!
     - `ensure_activity_group_created(caller, effect) -> GroupCreateOutcome(status="created"|"disabled"|"transient_error"|"permanent_error", conversation_id?, error?)` — idempotent via `client_key = f"pa-act-{effect.activity_id}"`.
2. **TX 1 — Per-Row Claim (Zero Batch Lease Starvation & Index-Friendly Queries):**
   - Iterates up to `20` times per tick, claiming **1 row per iteration** using two separate partial-index queries:
     - Query A (`idx_sa_due`): `SELECT id FROM scheduled_actions WHERE status = 'pending' AND COALESCE(next_attempt_at, run_at) <= :now ORDER BY COALESCE(next_attempt_at, run_at), id LIMIT 1 FOR UPDATE SKIP LOCKED`
     - Query B (`idx_sa_expired_lease`, when Query A returns none): `SELECT id FROM scheduled_actions WHERE status = 'running' AND leased_until <= :now ORDER BY leased_until, id LIMIT 1 FOR UPDATE SKIP LOCKED`
   - Before incrementing `attempts` on ANY claimed row (Query A defense-in-depth OR Query B expired lease), if `attempts >= max_attempts`:
     - **Case 1 (`delivery_progress.get("db_committed") is True`):** Activity is already published; finalize `status = 'succeeded'`, `executed_at = now`, `error_code = 'group_create_failed'`, `error_message = 'Activity published, but creating the activity group failed.'`, populate `execution_result` (`activity_id`, `group_conversation_id = None`), clear lease & `next_attempt_at`, arm waiting children in `(chain_depth ASC, id ASC)`, write warning `succeeded` event, commit TX 1, and run `run_publish_non_group_effects` once!
     - **Case 2 (`delivery_progress.get("delivered_cids")` or `delivery_progress.get("saved_kb_gids")` is non-empty):** Partial external delivery already succeeded; finalize `status = 'succeeded'`, `executed_at = now`, populate honest `execution_result` (`delivered_groups[]` + `failed_groups[]` marking remaining targets `max_attempts_exceeded`), clear lease & `next_attempt_at`, arm waiting children in `(chain_depth ASC, id ASC)`, write warning `succeeded` event, and commit TX 1!
     - **Case 3 (zero progress):** Clear lease & `next_attempt_at`, mark `status = 'failed'`, `executed_at = now`, `error_code = 'max_attempts_exceeded'`, write `failed` event, cascade-cancel waiting children in `(chain_depth ASC, id ASC)`, and commit TX 1!
   - Otherwise increment `attempts`, set `lease_token = uuid4()`, `leased_until = now + 90s`, `next_attempt_at = NULL`, `status = 'running'`, commit and close TX 1.
3. **Execution Phase (Strict Global Lock Order: `activities (id ASC)` → `scheduled_actions (chain_depth ASC, id ASC)`):**
   - **Payload Integrity Check:** Verify `hmac.compare_digest(compute_scheduled_payload_hash(sched.action_payload), sched.payload_sha256)` (mismatch → terminal `failed(payload_integrity_error)`).
   - **Core-DB inner actions (all 10 Core-DB types):**
     - **Crash-recovery resume (`publish_activity` with `delivery_progress.get("db_committed") is True`):** Skip TX 2 DB mutation and jump straight to `ensure_activity_group_created` + TX 3!
     - **TX 2:**
       1. Lock referenced `activities` (`id ASC FOR UPDATE`) **FIRST**.
       2. Verify `owner_user` is active and holds live `PermissionService` power (`required_power_for_action`). Failure → terminal `failed(permission_denied)`.
       3. Verify `Activity.status != CANCELLED` (`running -> cancelled(activity_cancelled)`) and, for the 4 versioned actions, `expected_activity_version == compute_activity_version(act, sessions)` (mismatch → `paused_stale(activity_changed)`).
       4. Execute `execute_single_core_db_action_in_tx(..., exclude_schedule_id=sched.id)`. Fire-time business `ValidationError` → terminal `failed(validation_failed)`.
       5. Fence update on **`scheduled_actions` SECOND** (`ORDER BY chain_depth ASC, id ASC FOR UPDATE` across self + `waiting_parent` children, verifying `id = :id AND lease_token = :token AND status = 'running'`). If fenced out → rollback TX 2 cleanly!
       6. **Atomic finalize branch:**
          - **Non-`publish_activity` OR `publish_activity` with `create_group == False` / `not MESSAGING_ENABLED`:** Set `status = 'succeeded'`, `lease_token = NULL`, `leased_until = NULL`, `executed_at = now`, `execution_result = ...`, arm any `waiting_parent` children (`status = 'pending', run_at = now + delay_minutes`), insert `succeeded` event row(s), and **commit TX 2**! Then outside TX 2 run `run_live_updated_post_effects` (or `run_publish_non_group_effects`) best-effort. **Zero post-TX2 crash/re-execution window!**
          - **`publish_activity` with `create_group == True` AND `MESSAGING_ENABLED`:** Set `delivery_progress["db_committed"] = True`, extend `leased_until = now + 90s`, **commit TX 2** → run `ensure_activity_group_created` outside DB TX:
            - On `"created"`: TX 3 (fenced on `lease_token`, locking `chain_depth ASC, id ASC`) stores `group_conversation_id` in `delivery_progress` & `execution_result`, sets `status = 'succeeded'`, `executed_at = now`, clears lease, arms waiting children, inserts `succeeded` event → commit TX 3 → run `run_publish_non_group_effects` **once**!
            - On `"transient_error"` and `attempts < max_attempts`: TX 3 releases to `pending` (`lease_token = NULL, leased_until = NULL, next_attempt_at = now + backoff`).
            - On `"permanent_error"` / `"disabled"` / `attempts >= max_attempts`: TX 3 sets `status = 'succeeded'` (activity IS published!), `executed_at = now`, `execution_result.group_conversation_id = None`, `error_code = 'group_create_failed'`, `error_message = 'Activity published, but creating the activity group failed.'`, clears lease, arms waiting children, inserts `warning` `succeeded` event → commit TX 3 → run `run_publish_non_group_effects` **once**!
   - **External inner actions (`post_group_notice`, `add/update/remove_group_knowledge`):**
     - **Step 2a (short read TX, then close):** Load `owner_user` (active?), live `PermissionService`, active org-bound `MessagingGroup` rows. If `include_parent_created_group == True`, load parent's `execution_result.group_conversation_id` (if missing → record `parent_group_not_created` in `failed_groups`; fail closed if zero other targets). If `linked_activity_id` is set, verify `Activity.status != CANCELLED` (`running -> cancelled`) and `expected_facts_version == compute_activity_facts_version(act, sessions)` (mismatch → `paused_stale(activity_facts_changed)`, zero sends!).
     - **Step 2b (live Messaging pre-flight OUTSIDE DB TX):** Re-verify live Messaging `manager` (`post_group_notice`) or `can_manage_assistant` (`*_group_knowledge`) via `list_all_members_as_service` for ALL undelivered target groups BEFORE sending any message.
       - **Precedence rule:** If `delivery_progress["delivered_cids"]` is empty and ANY/ALL target groups fail permanently (or after partial delivery ALL remaining targets fail permanently): if `len(delivered_cids) == 0` → terminal `failed(not_group_leader | not_group_member)` + cascade-cancel children; if `len(delivered_cids) >= 1` (already delivered on an earlier attempt) → terminal `succeeded` with honest `delivered_groups[]` + `failed_groups[]`! Transient 503/timeout → backoff retry (`next_attempt_at`).
     - **Step 2c (micro facts re-check & idempotent per-group execution OUTSIDE DB TX):**
       - Immediately before sending the first message on an activity-linked notice, run one micro read query confirming `compute_activity_facts_version` still matches `expected_facts_version` (tightening Step 2a→2c TOCTOU).
       - Skip any `conversation_id` in `delivery_progress["delivered_cids"]`.
       - Deterministic Schema-v6-safe `client_key`s (include `edit_rev`, NO attempt number, NO colons!):
         - Notice send: `f"sched-{sched.id}-v{sched.edit_rev}-{cid}"` (82 chars)
         - Notice knowledge: `f"sched-kb-{sched.id}-v{sched.edit_rev}-{group.id}"` (85 chars)
         - Standalone knowledge add/update: `f"sched-kba-{sched.id}-v{sched.edit_rev}-{group.id}"` / `f"sched-kbu-{sched.id}-v{sched.edit_rev}-{item_id}"` *(standalone `remove_group_knowledge` is naturally idempotent on retry via `DELETE /v1/groups/{gid}/knowledge/{item_id}`)*
       - Notice metadata MUST reuse `_build_org_notice_metadata` (`personal_assistant_executor.py:265-297`) extended with `proposal_id: Optional[uuid.UUID] = None` (omitting `proposalId` when `None`) and `scheduled_action_id: Optional[uuid.UUID] = None`, emitting `v: 1`, `kind: "org_notice"`, `skipKnowledgeExtraction: True`, `orgId`, `orgName`, optional `proposalId` (when `source_proposal_id` set), optional `title`, and `scheduledActionId: str(sched.id)` (strictly `<= 4096` UTF-8 B) so `cams-h5` `parseOrgNoticeMetadata` renders the `✦ Official Notice · <Org>` badge cleanly!
     - **TX 3 (fenced on `lease_token`, locking `scheduled_actions` in `chain_depth ASC, id ASC`):** Persist `delivery_progress`; if transient errors remain on undelivered groups and `attempts < max_attempts`, clear lease and set `status = 'pending', next_attempt_at = now + backoff`; else clear lease, set `executed_at = now`, finalize `succeeded` (if `>= 1` group delivered, honest `delivered_groups[]` + `failed_groups[]`) or `failed`, arm or cascade-cancel children, and insert `scheduled_action_events` row(s)!

### 4.3 Retryable vs. Terminal Classification Matrix

| Error Condition | Retryable? | Resulting Status | DM Alert (`scheduled_action_events`) |
| --- | --- | --- | --- |
| Messaging / AI Engine `5xx` or network timeout | **Yes** (`next_attempt_at` backoff `15s, 60s, 300s`, up to `max_attempts=4`) | `pending` → `failed` (`max_attempts_exceeded`) or partial `succeeded` | On terminal only |
| `owner_user` deactivated or `PermissionService` revoked | **No** | `failed` (`permission_denied`) + cascade-cancel children | Immediate |
| `owner_user` no longer Messaging `manager` / member | **No** | `failed` (`not_group_leader` / `not_group_member`) if 0 delivered; partial `succeeded` if `>=1` already delivered | Immediate |
| Fire-time business `ValidationError` (e.g. lockdown days) | **No** | `failed` (`validation_failed`) + cascade-cancel children | Immediate |
| Activity `CANCELLED` | **No** | `cancelled` (`activity_cancelled`) + cascade-cancel children | Immediate |
| Activity `act-*` or `facts-*` version drifted | **No** (human review) | `paused_stale` (`activity_changed` / `activity_facts_changed`); `waiting_parent` children stay `waiting_parent` | Immediate + Review/Cancel chips |
| Anchor session deleted / relative time shifted into past | **No** (human review) | `paused_stale` (`anchor_session_deleted` / `trigger_time_passed`) | Immediate + Reschedule/Cancel chips |

### 4.4 Atomic Activity/Session Reconciliation Hooks

Implement one flush-only helper **`reconcile_scheduled_actions_for_activity_tx(session, activity_id, *, event_kind, deleted_session_id=None, exclude_schedule_id=None)`** called **inside the same DB TX, pre-commit, while `Activity FOR UPDATE` is held**. It locks affected `scheduled_actions` + descendants in **`ORDER BY chain_depth ASC, id ASC FOR UPDATE`**, NEVER mutates `running` rows (caught by TX2/Step 2a), NEVER pauses `waiting_parent` rows (only cancels them on `ActivityStatus.CANCELLED`), and ALWAYS sets `next_attempt_at = NULL` whenever `run_at` shifts or status enters `paused_stale`/`cancelled`:

1. `ActivityService.apply_activity_update_in_tx` (`app/services/activity_service.py:1954-2207`) — add optional `exclude_schedule_id: Optional[uuid.UUID] = None`, call post-flush/pre-commit (automatically covers BOTH `PATCH /api/activities/{id}` AND executor `UpdateActivityAction` with zero double-call!).
2. `ActivityService.add_session` (`:127-242`) & `update_session` (`:300-407`) — both already lock `Activity FOR UPDATE` via `_prepare_team_schedule_edit` (`:1786-1797`); call after `_sync_activity_dates` + flush, BEFORE `session.commit()` (`:232`, `:397`).
3. `ActivityService.delete_session` (`:410-473`) — already locks `Activity FOR UPDATE` via `_prepare_team_schedule_edit` (`:437`). Because `linked_session_id` has NO FK, call `reconcile_scheduled_actions_for_activity_tx(..., deleted_session_id=session_id)` **AFTER `await session.delete(activity_session); await session.flush(); await ActivityService._sync_activity_dates(session, activity_id)` and BEFORE `await session.commit()` (`:458`)** so BOTH anchored rows (`anchor_session_deleted`) AND activity-linked notices (`facts-*` reflects the post-delete session list!) are reconciled accurately in one pass!
4. `ActivityService.publish_activity` (`:802-931`) — ensure `Activity FOR UPDATE`, call pre-commit (`:866`).
5. `PATCH /api/activities/{id}/registration-close` (`activities.py:1443-1500`), `PATCH /api/activities/{id}/registration-settings` (`:1541-1610`), and **`PATCH /api/activities/{id}/reviewers`** (`:474-506` — **MUST add `select(Activity).where(Activity.id == activity_id).with_for_update()`** before mutating `reviewer_emails`!) — call pre-commit.
6. `personal_assistant_executor.py` (`PublishActivityAction`, `AddSessionAction`, `UpdateSessionAction`, `DeleteSessionAction` — post-delete flush for `DeleteSessionAction`; pass `exclude_schedule_id` when running from a scheduled action!).
7. *Defense-in-depth:* `TeamActivityCommandService._execute` (`app/services/team_activity_commands.py:19-99`, inherited `.command`, action `'schedule_correction'` / `'cancel_activity'`, post-delete flush & pre-commit). *(Note: `CAMS` currently has no non-TEAM `ActivityStatus.CANCELLED` route; V3-S1b verifies `activity_cancelled` via DB fixture + hook unit tests until V3-M3 adds `cancel_activity`. Any unhooked writer bumping `Activity.updated_at`, such as `member_invite_service.py:79-81, 171-173`, is caught deterministically by TX2's `compute_activity_version` check!)*

### 4.5 Poison-Safe DM Notification Sweep & FK/Outbox-Safe Retention

- **`sweep_unsynced_scheduled_action_notifications`** (`IntervalTrigger(seconds=30)` in `app/main.py`):
  - Queries up to `50` due rows from `idx_sae_unsent_dm` (`notify_dm = TRUE AND dm_notified_at IS NULL AND dm_notify_attempts < 10 AND COALESCE(dm_next_attempt_at, created_at) <= now`, `ORDER BY COALESCE(dm_next_attempt_at, created_at), id`), joins `scheduled_actions.owner_user_id` and `scheduled_actions.linked_activity_id`, closes DB TX.
  - Builds `PersonalDmNotificationInput` (`idempotency_key = f"sae-{event.id}"`, `scheduled_action_id = str(event.scheduled_action_id) if event.recipient_user_id == scheduled_action.owner_user_id else None`, `activity_id = linked_activity_id`, pre-truncated `headline`/`body`/`severity`, and `suggestions = []` when `event.recipient_user_id != scheduled_action.owner_user_id`) and calls `AIEngineClient.send_personal_dm_notification(...)`.
  - On `404 personal_dm_not_found`: calls `_ensure_personal_dm_for_user(target_user=recipient_user, force_resync=True)` (new keyword flag on `personal_assistant_service.py:466-468` that bypasses cached `ai_synced_at` and forces `PUT /v1/personal-dms/{user_id}`) and retries once before backing off!
  - On `200`/`202`: marks `dm_notified_at = statement_timestamp()` (representing durable handoff into AI Engine's leased `runs` queue).
  - On transient failure / error: increments `dm_notify_attempts += 1`, records truncated `dm_last_error`, sets `dm_next_attempt_at = now + backoff` (`30s, 120s, 300s, 900s...`), so one failing event never starves later notifications!
- **Terminal retention sweep (`sweep_terminal_scheduled_actions`):** Runs daily; deletes terminal (`succeeded`, `failed`, `cancelled`) `scheduled_actions` older than `90` days in `ORDER BY chain_depth DESC, id ASC` batches ONLY where:
  1. `NOT EXISTS (SELECT 1 FROM scheduled_actions c WHERE c.depends_on_schedule_id = scheduled_actions.id)` (never aborts on a still-active/paused child!), AND
  2. `NOT EXISTS (SELECT 1 FROM scheduled_action_events e WHERE e.scheduled_action_id = scheduled_actions.id AND e.notify_dm = TRUE AND e.dm_notified_at IS NULL AND e.dm_notify_attempts < 10)` (never cascade-drops deliverable unsent DM alerts!).

---

## 5. Core HTTP Endpoints (`CAMS`)

All endpoints return `Cache-Control: no-store`.

### 5.1 Read-Only `AI -> Core` Endpoints (`/ai-tools/v2/*`)

Require Ed25519 `AI -> Core` JWT + `X-Campusly-Actor-Id` (`require_actor_id`) + **`PermissionService.require(session, actor, POWER_ACTIVITY_READ_INTERNAL, org_id=org_id)`** + `owner_user_id == actor.id`:

| Method & Path | Scope | Response DTO (`extra="forbid"`) |
| --- | --- | --- |
| `GET /ai-tools/v2/orgs/{org_id}/scheduled-actions` | `schedules:read` | `ScheduledActionsListOut` (filterable by `status` default active, optional `activity_id`, `limit <= 50`) |
| `GET /ai-tools/v2/orgs/{org_id}/scheduled-actions/{scheduled_action_id}` | `schedules:read` | `ScheduledActionDetailOut` (404 on foreign owner or org mismatch) |

### 5.2 H5 REST Endpoints (`/api/messaging/assistant/scheduled-actions*`)

Authenticated human JWT (`get_current_user`), gated by `require_messaging_enabled` + `AI_SCHEDULER_SLICE1_ENABLED` + owner-only check (`owner_user_id == current_user.id`):

| Method & Path | Allowed Source Status | Request / Behavior |
| --- | --- | --- |
| `GET /api/messaging/assistant/scheduled-actions` | Any | Query: `org_id?`, `status?`, `activity_id?`, `limit=50`. Returns `ScheduledActionsListOut` with hydrated activity/group names and `run_at_local_label`. |
| `GET /api/messaging/assistant/scheduled-actions/{id}` | Any | Returns `ScheduledActionDetailOut` (including `events[]`; 404 for foreign owner). |
| `PATCH /api/messaging/assistant/scheduled-actions/{id}` | `waiting_parent`, `pending` *(reject `paused_stale` with `409 schedule_paused_stale` — use `/resume`!)* | Body (`extra="forbid"`): required `expected_edit_rev: int`; optional `trigger`, `delay_minutes`, `updated_notice_title?`, `updated_notice_text?` (at least one mutation field; `trigger` and `delay_minutes` mutually exclusive). Executes shared trigger & notice write-set §4.1.1 and returns `ScheduledActionDetailOut`. |
| `POST /api/messaging/assistant/scheduled-actions/{id}/resume` | `paused_stale` ONLY (`409` otherwise) | Body (`extra="forbid"`): required `expected_edit_rev: int`; optional `trigger`, `updated_notice_title?`, `updated_notice_text?` (trigger required when `run_at <= now + 60s` or `pause_reason in ('trigger_time_passed', 'anchor_session_deleted')`). Executes shared write-set §4.1.1, refreshes `expected_activity_version` / `expected_facts_version` + `action_payload`, clears `pause_reason = NULL`, always resets `attempts = 0`, moves `paused_stale -> pending`, returns `ScheduledActionDetailOut`. |
| `POST /api/messaging/assistant/scheduled-actions/{id}/cancel` | `waiting_parent`, `pending`, `paused_stale` (idempotent on `cancelled`; `409` on `running`/`succeeded`/`failed`) | Body (`extra="forbid"`): required `expected_edit_rev: int` (ignored when already `cancelled`). Locks `activities (id ASC)` → `scheduled_actions (chain_depth ASC, id ASC)`, sets `status = 'cancelled'`, `cancelled_at = now`, clears `pause_reason`/`next_attempt_at`, cascade-cancels all `waiting_parent` children, writes `cancelled` events, returns `ScheduledActionDetailOut`. |
| `POST /api/messaging/assistant/scheduled-actions/{id}/run-now` | `pending` ONLY (`409 schedule_paused_stale` / `already_running` / `waiting_parent` / terminal) | Body (`extra="forbid"`): required `expected_edit_rev: int`. Asynchronous **`202 Accepted`**! Sets `next_attempt_at = now()` (preserving `run_at`), nudges background sweep, returns `ScheduledActionDetailOut` immediately. |

---

## 6. Conformance & Verification Checklist (`V3-S1`)

1. **Migration, check constraints & FK/outbox-safe retention (`CAMS`):** Clean upgrade from `a9d4e7c2f510`; every state transition satisfies all CHECK constraints (`ck_sa_lease_pair`, `ck_sa_pause_reason_pair`, `ck_sa_non_waiting_run_at`, `ck_sa_source_revision_pair`); `delete_session` pauses anchored rows with `anchor_session_deleted` AND pauses activity-linked notices with `activity_facts_changed` via post-delete flush; retention skips a 90-day-old `succeeded` parent while its child is still `paused_stale` AND skips rows with unsent deliverable DM alerts.
2. **Atomic chaining & `include_parent_created_group`:** 2-step proposal `[publish_activity(create_group=True), post_group_notice(depends_on_ref, include_parent_created_group=True, conversation_ids=[cess])]` creates both rows atomically under activity lock; Step 1 publishes → `create_group` retry NEVER re-sends student push (push runs once after TX 3!) → Step 2 delivers to BOTH `cess` and the newly created group with full `_build_org_notice_metadata` + `scheduledActionId`; parent failure/cancel cascade-cancels Step 2 with zero sends; permanent `create_group` failure marks Step 1 `succeeded` (`error_code='group_create_failed'`) rather than lying that publish failed.
3. **Deadlock & concurrency barrier tests (`NullPool`):** Concurrent `PATCH /api/activities/{id}` vs. `DELETE /sessions/{sid}` vs. `PATCH /reviewers` vs. `sweep_due_scheduled_actions` vs. `cancel` cascade completes with zero deadlocks under `activities (id ASC) -> scheduled_actions (chain_depth ASC, id ASC)`; two sweep workers claim disjoint rows; stale `lease_token` fencing aborts cleanly.
4. **Atomic Core-DB finalize & crash recovery:** Non-publish actions (`update_activity`, `add_session`, live `create_attendance_window`, `assign_session_volunteers`) commit mutation + `succeeded` atomically in TX 2 and run `live_updated` post-commit effects; simulated crash between TX 2 and TX 3 on `publish_activity(create_group=True)` resumes `ensure_activity_group_created` without re-publishing or double-pushing.
5. **Stale-fact, `facts_version` exposure, `expected_edit_rev` & `next_attempt_at` clearing:** `GET /ai-tools/v2/activities/{id}` returns `facts_version`; `compute_activity_facts_version` works on `DRAFT` and ignores student signups / `reviewer_emails` / `DRAFT->PUBLISHED`; venue/time edit shifts relative `run_at`, clears `next_attempt_at`, AND pauses (`paused_stale`, `activity_facts_changed`); stale `expected_edit_rev` rejects with `409 stale_scheduled_action`; `ActivityStatus.CANCELLED` fixture auto-cancels linked/relative actions + waiting children.
6. **Recursive `exclude_unset=True`, `payload_sha256` JSONB round-trip, partial-delivery resume & expired-lease partial finish:** Nested `UpdateActivityAction.patch` and `UpdateGroupKnowledgeAction` inside `schedule_action` produce identical C7 hashes across AI Engine & Core; `compute_scheduled_payload_hash` matches after Postgres JSONB round-trip; simulated 503 on group 3 of 3 retries ONLY group 3 with `sched-{id}-v{edit_rev}-{cid3}` (zero duplicates); expired lease at `attempts == max_attempts` with `delivered_cids` non-empty finalizes honest partial `succeeded` (with `executed_at`) rather than `failed`; resuming a partial-delivery `paused_stale` row resets `attempts = 0` cleanly (no `ck_sa_attempts_bounds` violation) while rejecting notice-text edits with `409 delivery_already_started`.
7. **AI-offline resilience & poison-safe DM outbox:** Stopping `campusly-ai-engine` does NOT block Core from executing due Core/Messaging schedules on time; restarting `campusly-ai-engine` drains `scheduled_action_events` via `sweep_unsynced_scheduled_action_notifications` (verifying `404` → `force_resync=True` recovery and poison-row backoff isolation).
