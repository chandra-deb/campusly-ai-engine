# Core Command Center, Multi-Group Notices & Member-Request Handoff Contract (`V3-M2`)

**Status:** Frozen for **V3-M2-M0** (unlocks **V3-M2a** `campusly-ai-engine`, **V3-M2b** `Campusly-Core`, and parallel **V3-M2-UI** `cams-h5`).
**Companion contracts:**
- [V3-M2 Command Center Design](../specs/2026-12-26-v3-m2-command-center-design.md)
- [Core Org Members & Dynamic Powers Contract (`V3-M1`)](core-org-powers-v3.md)
- [Core AI-Tools & Personal Assistant V2 Contract](core-ai-tools-v2.md)
- [AI Engine HTTP API & Messaging Metadata Contract §5.8](engine-api.md)
- [V3-M2 Frontend Implementation Guide (`cams-h5`)](../guides/frontend-v3-m2-command-center-guide.md)

**Key Invariants:**
- **Zero `CAMS` database migrations** (all new state uses existing `organization_power_grants`, `ai_personal_dms`, `ai_approval_receipts`, and `messaging_groups`; `ai_approval_receipts.decision` stays `'approve' | 'cancel'`).
- **Zero `campusly-messaging` Schema v6 changes** (`f8-verified` untouched).
- **Canonical Group vs Conversation IDs (NEVER conflate!):**
  - `group_id = str(MessagingGroup.id)` — canonical Core group ID and AI Engine `groups.id` (`/v1/groups/{group_id}/*`).
  - `conversation_id = str(MessagingGroup.conversation_id)` — canonical Messaging Engine conversation UUID (`/v1/conversations/{conversation_id}/*`) and H5 room route ID.
  - Both UUIDs are independent (`CAMS/app/services/messaging_service.py:656-677`, `ai_assistant_service.py:831-834`). Every group summary, hydrated group, and delivery item exposes **both** `group_id` and `conversation_id`.
- **Messaging Schema v6 Wire Compliance:**
  - Every deterministic `client_key` MUST match `^[A-Za-z0-9._-]{1,128}$` (NO colons `:`!).
  - Every outbound message text MUST fit within Messaging's `1..8192` **UTF-8 bytes** limit (not merely characters — validated explicitly for multibyte CJK/emoji!).
  - Every outbound `metadata` object MUST satisfy Messaging Schema v6 bounds (`<= 4096` UTF-8 bytes, depth `<= 6`, no floats).
- **Strict `extra="forbid"` lockstep rollout:** All new fields on `OrganizerOrgContext`, `PersonalDmOrgOut`, `HydratedEntities`, `ProposalExecutionResultOut`, `ProposalDetailOut`, `AIBeginDecisionOut`, and all 15 new `V2Action` types MUST be deployed in `campusly-ai-engine` (**V3-M2a**) before or simultaneously with `CAMS` (**V3-M2b**).
- **Zero write scopes on AI Engine:** Every `/ai-tools/v2/*` endpoint in Core remains strictly **read-only or dry-run validate**. All business, Messaging, Leader Panel, and member-request mutations execute from Core ONLY after an authenticated user taps Approve on `POST /api/messaging/assistant/proposals/{proposal_id}/decisions`.

---

## 1. `POWER_CATALOG` Addition & Description Alignment (`CAMS/app/services/power_catalog.py`)

Add **1** operational power (zero DB migration):

| `id` | `category` | `label` | `description` | `implies` | `risk_level` |
| --- | --- | --- | --- | --- | --- |
| `group_notice.send` | `group_assistant` | Publish group notices | Draft and publish official organization notices into org groups you lead | `["activity.read_internal"]` | `high` |

- **Preset update:** Add `"group_notice.send"` to the `event_manager` preset's `direct_powers` (making `event_manager` cover all **11** live operational powers). `event_ops`, `applications_reviewer`, and `activity_drafter` are unchanged.
- **Description alignment (`group_assistant.manage`):** Update `group_assistant.manage` description in `power_catalog.py` to cover both the Group Leader Panel and Personal DM zero-hop group operations (knowledge, escalations, and conflicts across org groups the caller belongs to).
- **Fail-closed on existing members:** Real `PRESIDENT`, `Acting President`, and `ADMIN` automatically inherit `group_notice.send`; existing regular `MEMBER`s do NOT receive it until explicitly granted by the Real President (or org-owning Admin).

---

## 2. New Core Messaging Client Primitive (`CAMS/app/messaging/engine_client.py`)

Add one method to `MessagingEngineClient` (zero changes to `MessagingTokenMinter`, which already supports `mint_human_token(user_id=..., scopes="send", ttl_seconds=60)`):

```python
async def send_message_as_human(
    self,
    conversation_id: str,
    user_id: str,
    *,
    client_key: str,
    text: str,
    reply_to_seq: Optional[int] = None,
    metadata: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
```
- Mints a fresh least-privilege human token `mint_human_token(user_id=user_id, scopes="send", ttl_seconds=60)`.
- Validates `client_key` matches `^[A-Za-z0-9._-]{1,128}$` and `len(text.encode("utf-8")) <= 8192`.
- Calls `POST /v1/conversations/{conversation_id}/messages` with `{ "client_key": client_key, "text": text, ... }` (omitting `null` optional fields).
- Returns parsed Messaging `Message` payload (`id`, `seq`, `created_at`, ...).
- Raises `EngineHTTPStatusError` on non-2xx: Messaging Schema v6 returns uniform `404 unavailable` when the caller is not a member or the conversation does not exist, `403` on token scope failure, and `409 key_conflict` on payload mismatch for the same `client_key`. Core maps `404` on send to `not_group_member` / `group_not_found`.
- **Mandatory `org_notice` metadata format (obeys Schema v6 `<= 4096` UTF-8 B / depth `<= 6` / no floats):**
  ```json
  {
    "v": 1,
    "kind": "org_notice",
    "skipKnowledgeExtraction": true,
    "orgId": 12,
    "orgName": "CESS",
    "title": "Venue Change",
    "proposalId": "7c9e6679-7425-40de-944b-e07fc1f90ae7"
  }
  ```
  - `title` is optional (omitted if `null`/empty); `orgName` and `title` are deterministically UTF-8 truncated if needed so serialized metadata stays strictly `<= 4096` UTF-8 bytes.
  - Plain-text fallback wire `text` is prefixed with `**<title>**\n\n` when `title` is set (formatted wire text MUST fit `<= 7600` UTF-8 bytes, safely under Messaging's 8,192-byte hard cap even for 100% 3–4 byte CJK/emoji).
  - Escalation replies and conflict clarifications sent via `send_message_as_human` carry `{ "v": 1, "kind": "escalation_reply" | "conflict_clarification", "skipKnowledgeExtraction": true, "orgId": <int>, "proposalId": "<uuid>" }`.
  - `skipKnowledgeExtraction: true` (and `kind == "org_notice"`) guarantees AI Engine's 3-layer V1 guard (`intake/triggers.py`, `intake/handler.py`, `agents/leader_run.py`) NEVER double-extracts knowledge or spuriously closes reply escalations from V3-M2 posts.

---

## 3. New & Extended Read-Only `AI -> Core` Endpoints (`/ai-tools/v2/*`)

All routes require Ed25519 `AI -> Core` JWT + mandatory `X-Campusly-Actor-Id` (`require_actor_id`) and return `Cache-Control: no-store`.

### 3.0 Additive Governance Flags on `OrganizerOrgContext` & `PersonalDmOrgOut`
Add **2** boolean fields (default `False`, lockstep across `CAMS` `app/schemas/ai_tools_v2.py`, `campusly-ai-engine` `core/v2_models.py`, and `cams-h5` `chat.models.ts`):
- `can_manage_members: bool = False` — `True` iff `PermissionService.can_manage_org_members(session, user, org_id)` (active Real `PRESIDENT` or org-owning `ADMIN`; `False` for Acting Presidents and Members).
- `can_manage_acting_presidents: bool = False` — `True` iff caller is an active Real `PRESIDENT` (`role == "PRESIDENT"` and `is_acting == False`; `False` for Acting Presidents, Members, and non-student ADMINs, matching `CAMS/app/api/dependencies/auth.py:395-432` `require_real_president_of_org`).

### 3.1 `GET /ai-tools/v2/orgs/{org_id}/groups`
- **Scope:** `groups:manage_read` + `X-Campusly-Actor-Id` (requires `activity.read_internal` on `org_id`).
- **Query params:** `limit: int = Query(default=25, ge=1, le=50)`.
- **Purpose:** Lists active org-bound groups (`messaging_groups.org_id == org_id AND status == 'active' AND conversation_id IS NOT NULL`), enriched outside any open DB transaction with the caller's live Messaging membership/role and effective posting/management flags.
- **Response `200` (`OrgGroupsListOut`, `extra="forbid"`):**
```json
{
  "org_id": 12,
  "groups": [
    {
      "group_id": "11111111-2222-4333-8444-555555555555",
      "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
      "name": "Python Workshop Group",
      "activity_id": 101,
      "assistant_enabled": true,
      "linked_activity_ids": [101],
      "member_count": 48,
      "caller_is_member": true,
      "caller_role": "manager",
      "can_post_notice": true,
      "can_manage_assistant": true,
      "membership_lookup_failed": false
    }
  ]
}
```
- **Exact semantics, fan-out bounds & failure degradation:**
  - `group_id = str(MessagingGroup.id)` and `conversation_id = str(MessagingGroup.conversation_id)` (distinct UUIDs!).
  - **Zero DB TX across HTTP:** Core queries active `MessagingGroup` rows + `messaging_group_activities` + caller's `PermissionService` powers in a short read DB transaction, closes the session, and then fetches live Messaging membership via `list_all_members_as_service` with bounded concurrency (`asyncio.Semaphore(5)`), per-group timeout `3.0s`, and overall fan-out budget `10.0s`.
  - `member_count: int | None` counts **`kind == "human"` members only** (matching `CAMS/app/services/messaging_service.py:1017`), and is set to **`null`** when `caller_is_member == False` (privacy rule: non-member organizers see org group directory metadata — `group_id`, `conversation_id`, `name`, `activity_id`, `assistant_enabled`, `linked_activity_ids` — solely to target `submit_president_request(add_org_group_leader)`, with zero messages, member lists, or group headcounts exposed).
  - `caller_role: Literal["manager", "member"] | None` (`None` when `caller_is_member == False`).
  - `can_post_notice`: `not membership_lookup_failed` AND `caller_role == "manager"` AND `PermissionService.can(session, actor, "group_notice.send", org_id=org_id)`.
  - `can_manage_assistant`: `not membership_lookup_failed` AND `assistant_enabled == True` AND `caller_is_member == True` AND (`caller_role == "manager"` OR `PermissionService.can(session, actor, "group_assistant.manage", org_id=org_id)`).
  - Non-member groups remain listed (`caller_is_member: false`, `caller_role: null`, `member_count: null`, `can_post_notice: false`, `can_manage_assistant: false`) so Personal Assistant can offer `submit_president_request(add_org_group_leader)` without exposing any messages, member lists, or headcounts.
  - **Per-group degradation:** If Messaging returns `404` for a conversation (deleted/archived upstream), omit that row; if Messaging times out or returns `5xx` for a subset of groups, fail closed on those rows (`member_count: null`, `caller_is_member: false`, `caller_role: null`, `can_post_notice: false`, `can_manage_assistant: false`, `membership_lookup_failed: true`). If `>= 1` group exists and **every** Messaging lookup fails with timeout/`5xx`, return `503 {"error": "messaging_unavailable"}`.
  - Ordered by `created_at DESC, id DESC`, capped at `limit <= 50`.

### 3.2 `GET /ai-tools/v2/orgs/{org_id}/members`
- **Scope:** `org_members:read` + `X-Campusly-Actor-Id` (requires `PermissionService.can_view_org_team(session, actor, org_id)` — Real `PRESIDENT`, `Acting President`, or org-owning `ADMIN`; `403 permission_denied` for `MEMBER`).
- **Response `200`:** Reuses exact `OrgMemberListResponse` schema from [Core Org Powers Contract §4.2](core-org-powers-v3.md#42-get-apiorganizationsorg_idmembers).

### 3.3 `GET /ai-tools/v2/orgs/{org_id}/power-audit`
- **Scope:** `org_members:read` + `X-Campusly-Actor-Id` (requires `can_view_org_team`).
- **Query params:** `student_id?` (int), `limit` (`1..50`, default `20`).
- **Response `200`:** Reuses exact `OrgPowerAuditResponse` schema from [Core Org Powers Contract §4.7](core-org-powers-v3.md#47-get-apiorganizationsorg_idpower-audit).

### 3.4 `GET /ai-tools/v2/power-catalog`
- **Scope:** `org_members:read` + `X-Campusly-Actor-Id` (requires `personal_assistant.use`).
- **Response `200`:** Reuses exact `PowerCatalogResponse` schema from [Core Org Powers Contract §4.1](core-org-powers-v3.md#41-get-apiorganizationspower-catalog).

---

## 4. Extended `V2Action` Catalog (`15` New Actions — `extra="forbid"`)

All 12 existing V2 actions remain byte-for-byte unchanged. V3-M2 adds **15** typed actions discriminated by `"type"` (27 total across V2 + V3-M2).

- **Universal variant rule for all 15 new actions:** Every proposal containing any V3-M2 action emits **`allowed_variants = ["execute"]`** and **`preferred_variant = "execute"`** (matching V2 non-create bundles in `personal_assistant_executor.py:1720-1728` and `personal-proposal-card.vue:847-859`).
- **Universal UTF-8 byte & trim rules:** Every text field is trimmed and validated non-blank after trim. Any action that posts to Messaging validates formatted UTF-8 byte length `<= 7600` bytes (strictly under Messaging's 8,192-byte cap).
- **Universal `activity_id` / `knowledge_activity_id` validation & naming convention:** Hybrid chat+knowledge actions (`post_group_notice`, `answer_group_escalation`) intentionally name the optional field `knowledge_activity_id`, whereas pure knowledge actions (`add_group_knowledge`, `update_group_knowledge`) name it `activity_id`. Whenever non-null on any of those four actions, Core validates in dry-run AND pre-flight execution that the activity exists, belongs to `org_id`, and is not excluded (reusing `CAMS/app/services/ai_assistant_service.py:1639-1664`).
- **Reject disabled-toggle companion fields (`422` Pydantic validator):**
  - `post_group_notice` (and inner `PostNoticeRequestPayload`): reject non-null `knowledge_topic`, `knowledge_statement`, or `knowledge_activity_id` when `save_as_knowledge == False`.
  - `answer_group_escalation`: reject non-null `knowledge_topic`, `knowledge_statement`, or `knowledge_activity_id` when `save_to_knowledge == False`.
  - `resolve_group_conflict`: reject non-null `clarification_text` when `post_clarification_to_group == False`.
- **Two-phase dry-run validation (`POST /ai-tools/v2/proposals/validate`):** Core NEVER performs Messaging or AI Engine HTTP calls inside `SET TRANSACTION READ ONLY`! `ai_tools_v2_service.py` runs:
  - **Phase A (short `READ ONLY` DB transaction, then close/rollback):** Resolve caller powers/roles (`PermissionService`), validate Core DB entities (org, activities, sessions, students, org members, active `MessagingGroup` rows by `conversation_id` or `group_id` with `group.org_id == org_id`), compute DB `expected_versions`, hydrate DB entities, and collect external verification targets.
  - **Phase B (external HTTP outside any DB TX, bounded concurrency & timeout):** Verify live Messaging membership/manager role (for notices, group replies, group leader additions), verify AI Engine open escalation/conflict/active knowledge existence & hydrate `escalations`/`knowledge_items` (for Pillar 2 actions), and validate inner Real-President checks (for `submit_president_request`). Structured validation failures return `valid: false` with `ProposalValidationErrorItem(code=..., field=..., message=...)` (not HTTP 403) whenever the assistant can pivot (e.g. `not_group_leader`, `not_group_member`, `president_not_group_leader`, `no_real_president`).

### 4.1 Pillar 1 — Multi-Group Approved Notices (1 Action)

| `type` | Required Authority | Payload Fields (`extra="forbid"`) |
| --- | --- | --- |
| `post_group_notice` | `group_notice.send` on `org_id` **AND** live Messaging `manager` on every target group | `conversation_ids`: `list[str]` (`1..10` distinct valid UUIDs of active `MessagingGroup` rows with `group.org_id == org_id`); `title?`: trimmed non-blank str (`1..120` chars, `<= 360` UTF-8 bytes); `text`: trimmed non-blank str (`1..2000` chars; formatted wire text `<= 7600` UTF-8 bytes); `save_as_knowledge`: `bool = False`; `knowledge_topic?`: trimmed non-blank str (`1..120` chars); `knowledge_statement?`: trimmed non-blank str (`1..1000` chars); `knowledge_activity_id?`: `int >= 1` (same-org non-excluded activity). |

- **Knowledge derivation when `save_as_knowledge == True`:**
  - `topic = (knowledge_topic or title or "Announcement").strip()[:120]` (guaranteed non-blank `1..120` chars).
  - `statement = (knowledge_statement or text).strip()`. If `knowledge_statement` is omitted and `len(text.strip()) > 1000`, Core deterministically truncates to `text.strip()[:999] + "…"` (1000 chars) and emits a dry-run `warning` (*"Notice text exceeds 1000 characters; saved group knowledge will be shortened to 1000 characters unless knowledge_statement is provided."*).
  - Core resolves each `conversation_id` to its canonical `group_id = str(MessagingGroup.id)` and calls AI Engine `POST /v1/groups/{group_id}/knowledge` with `client_key = f"notice-kb-{proposal_id}-r{revision}-{group_id}"` and `author_sub = f"human:{caller.id}"`.
- **Messaging `client_key`:** `f"notice-{proposal_id}-r{revision}-{conversation_id}"` (84 chars, strictly matching `^[A-Za-z0-9._-]{1,128}$`).
- **Dry-run checks:**
  - Missing `group_notice.send` → `missing_power` (`group_notice.send`).
  - Caller holds `group_notice.send` but is NOT a Messaging `manager` of one or more target groups → `ProposalValidationErrorItem(code="not_group_leader", ...)` listing the exact group names/`conversation_ids` so AI Engine offers `submit_president_request(add_org_group_leader)`.
  - If `save_as_knowledge == True` and some target groups have `assistant_enabled == False`, emits non-blocking `warning`.

### 4.2 Pillar 2 — Zero-Hop Group Escalations, Conflicts & Knowledge (6 Actions)

All 6 actions address groups by **`group_id = str(MessagingGroup.id)`** (AI Engine's canonical `groups.id`), require `group_assistant.manage` on `org_id` AND live Messaging membership (`can_manage_assistant == True`, verified in Phase B; non-member organizers get `ProposalValidationErrorItem(code="not_group_member", ...)` prompting `add_org_group_leader`). Whenever an action posts a human reply/clarification into Messaging, Core looks up `MessagingGroup.conversation_id` from `group_id`.

| `type` | Payload Fields (`extra="forbid"`) | Execution Order & Behavior |
| --- | --- | --- |
| `answer_group_escalation` | `group_id` (UUID str, `MessagingGroup.id`), `escalation_id` (`int >= 1`), `reply_text` (trimmed `1..2000` chars, `<= 7600` UTF-8 B), `post_reply_to_group: bool = True`, `save_to_knowledge: bool = True`, `knowledge_topic?` (trimmed `1..120`), `knowledge_statement?` (trimmed `1..1000`), `knowledge_activity_id?` (`int >= 1`) | **Close-first (zero orphan group messages!):** (1) Call AI Engine `POST /v1/groups/{group_id}/escalations/{escalation_id}/answer` (JWT `actor_id=caller.id`) with body `{ idempotency_key: f"esc-ans-{proposal_id}-r{revision}-{escalation_id}", reply_text, post_reply_to_group, save_to_knowledge, topic, statement, activity_id: knowledge_activity_id, author_sub: f"human:{caller.id}" }` (if `topic`/`statement` omitted, AI Engine defaults to `escalation.topic[:120]` and `reply_text.strip()[:999] + "…"` when `>1000` else `reply_text.strip()`). AI Engine atomically validates open question, saves optional knowledge, closes escalation, and returns **`message_seq`** + `knowledge_item_id`. (2) If `post_reply_to_group == True`, send human reply to `group.conversation_id` via `send_message_as_human` with `reply_to_seq = answer_out.message_seq`, `client_key = f"esc-ans-{proposal_id}-r{revision}-{escalation_id}"`, and `skipKnowledgeExtraction: true` metadata. |
| `resolve_group_conflict` | `group_id` (UUID str), `conflict_id` (`int >= 1`), `resolution_action: Literal["choose_item", "confirm_core"]`, `winning_item_id?` (`int >= 1`, required iff `choose_item`), `post_clarification_to_group: bool = False`, `clarification_text?` (trimmed `1..2000` chars, `<= 7600` UTF-8 B, required iff `post_clarification_to_group`) | **Resolve-first (idempotent on retry!):** (1) Call AI Engine `POST /v1/groups/{group_id}/conflicts/{conflict_id}/resolve` (JWT `actor_id=caller.id`) with optional `idempotency_key = f"conf-res-{proposal_id}-r{revision}-{conflict_id}"`. (2) If `post_clarification_to_group == True`, send clarification to `group.conversation_id` via `send_message_as_human` (`client_key = f"conf-clar-{proposal_id}-r{revision}-{conflict_id}"`, `skipKnowledgeExtraction: true`). |
| `dismiss_group_escalation` | `group_id` (UUID str), `escalation_id` (`int >= 1`) | Calls AI Engine `POST /v1/groups/{group_id}/escalations/{escalation_id}/dismiss` (JWT `actor_id=caller.id`). |
| `add_group_knowledge` | `group_ids` (`list[str]`, `1..10` distinct active assistant-enabled `MessagingGroup.id`s in `org_id`), `topic` (trimmed `1..120`), `statement` (trimmed `1..1000`), `status: Literal["answer", "pending"] = "answer"`, `activity_id?` (`int >= 1`) | Loops `group_ids` calling idempotent AI Engine `POST /v1/groups/{gid}/knowledge` (JWT `actor_id=caller.id`) with `client_key = f"kb-add-{proposal_id}-r{revision}-{action_index}-{gid}"` and `author_sub = f"human:{caller.id}"`. |
| `update_group_knowledge` | `group_id` (UUID str), `item_id` (`int >= 1`), `topic?` (trimmed `1..120`), `statement?` (trimmed `1..1000`), `status?` (`"answer" \| "pending"`), `activity_id?` (`int \| None`) | At least one mutable field MUST be in `model_fields_set`. **C7 canonical serialization rule:** AI Engine's `serialize_v2_action` (`core/v2_models.py`) MUST serialize `UpdateGroupKnowledgeAction` with `exclude_unset=True` (always emitting `type`, `group_id`, `item_id`, plus ONLY fields present in `model_fields_set`, preserving explicit `activity_id: null`). Core (`app/schemas/ai_tools_v2.py:93-116`) hashes the exact raw action dicts it receives and forwards those same raw fields (or `model_dump(exclude_unset=True)`) to AI Engine `PATCH /v1/groups/{group_id}/knowledge/{item_id}` (JWT `actor_id=caller.id`) with `client_key = f"kb-upd-{proposal_id}-r{revision}-{action_index}-{item_id}"` so explicit `activity_id: null` clears the link (`api/knowledge.py:260-261`) and retries are idempotent! |
| `remove_group_knowledge` | `group_id` (UUID str), `item_id` (`int >= 1`) | Calls AI Engine `DELETE /v1/groups/{group_id}/knowledge/{item_id}` (JWT `actor_id=caller.id`). |

### 4.3 Pillar 3 — Conversational Org Delegation (7 Actions)

**Governance authority split (matches existing `CAMS` REST routes verbatim!):**
- `add_org_member`, `update_org_member_powers`, `update_org_member_title`, `remove_org_member`, `add_org_group_leader`: require **`PermissionService.can_manage_org_members(session, caller, org_id)`** — active Real `PRESIDENT` or org-owning `ADMIN` (`can_manage_members == True`). **Always `403` for Acting Presidents and Members.**
- `assign_acting_president`, `revoke_acting_president`: require active **Real student `PRESIDENT` only** (`can_manage_acting_presidents == True`, matching `CAMS/app/api/dependencies/auth.py:395-432` `require_real_president_of_org`). **Always `403` for Acting Presidents, Members, and non-student ADMINs.**

**Mandatory Service-Layer Flush-Only Refactor (`V3-M2b` — required for Step 2 atomicity!):**
- Existing `org_member_service.py` methods (`add_org_member:445`, `update_org_member:485`, `replace_org_member_powers:586`, `remove_org_member:644`) and acting-president endpoint handlers (`CAMS/app/api/endpoints/organizations.py:254-370`) currently call `await session.commit()` internally.
- Calling committing services inside `execute_approved_proposal`'s single PostgreSQL transaction would break atomic rollback and prematurely release `pg_advisory_xact_lock`.
- Therefore, **V3-M2b MUST extract flush-only transactional helpers** (`_add_org_member_tx`, `_update_org_member_title_tx`, `_update_org_member_powers_tx`, `_remove_org_member_tx`, `_assign_acting_president_tx`, `_revoke_acting_president_tx`) that accept an active `AsyncSession`, call `acquire_org_member_lock(session, org_id=...)`, call ONLY `session.flush()`, and NEVER call `session.commit()`. Existing REST routes wrap those same helpers with a single `commit()`; `execute_approved_proposal` calls them directly inside Step 2's single transaction so multi-action bundles like `[revoke_acting_president, remove_org_member]` are genuinely atomic!

| `type` | Payload Fields (`extra="forbid"`) | Behavior |
| --- | --- | --- |
| `add_org_member` | `student_id` (`int >= 1`), `display_title?` (trimmed `<= 64`), `preset_id?` (str), `powers?` (`list[str]`, unique catalog IDs), `expires_at?` (aware UTC `> now + 60s`) | Calls `_add_org_member_tx` inside Step 2 Core DB TX. `preset_id` and `powers` are mutually exclusive (both omitted = 0-power `MEMBER`). Rejects unknown powers or `personal_assistant.use`. |
| `update_org_member_powers` | `student_id` (`int >= 1`), `mode: Literal["replace", "add", "revoke"] = "replace"`, `preset_id?` (str), `powers?` (`list[str]`), `expires_at?` (aware UTC `> now + 60s`) | Calls new `_update_org_member_powers_tx` inside Step 2 Core DB TX. **Exact validation matrix:**<br>• `mode == "replace"`: **exactly one** of `preset_id` or `powers` must be non-null; `powers=[]` is allowed (revokes all grants, leaving 0-power `MEMBER`); `expires_at` (optional) applies to all resulting grants.<br>• `mode == "add"`: **exactly one** of `preset_id` or `powers` must be non-null; if `powers` is provided, `len(powers) >= 1`; existing active grants NOT in the add-set are **preserved untouched**; for powers already actively held, if `expires_at` differs from the existing row's `expires_at`, revoke prior row with `revoke_reason="expiry_updated"` and insert fresh row, else no-op.<br>• `mode == "revoke"`: `powers` is **required** (`len(powers) >= 1`), `preset_id` MUST be `None`, `expires_at` MUST be `None`; revokes matching active rows with `revoke_reason="revoked"` (document `"revoked"` in `OrganizationPowerGrant` docstring); dry-run emits a non-blocking warning if a revoked power remains effectively implied by another retained power.<br>• All modes reject unknown power IDs, duplicate entries in `powers`, and derived `"personal_assistant.use"`. |
| `update_org_member_title` | `student_id` (`int >= 1`), `display_title` (`str \| None`, trimmed `<= 64`, `None` clears title) | Calls `_update_org_member_title_tx` inside Step 2 Core DB TX. |
| `remove_org_member` | `student_id` (`int >= 1`) | Calls `_remove_org_member_tx` inside Step 2 Core DB TX (rejects if student is an active Acting President UNLESS an earlier action in the same Core-DB bundle is `revoke_acting_president(student_id)`!). |
| `assign_acting_president` | `student_id` (`int >= 1`) | Calls `_assign_acting_president_tx` inside Step 2 Core DB TX (real student `PRESIDENT` only; rejects real president self-assign; idempotent if already acting). |
| `revoke_acting_president` | `student_id` (`int >= 1`) | Calls `_revoke_acting_president_tx` inside Step 2 Core DB TX (real student `PRESIDENT` only; idempotent; leaves underlying `MEMBER` row & grants intact). |
| `add_org_group_leader` | `student_id` (`int >= 1`), `conversation_ids` (`list[str]`, `1..10` distinct active `MessagingGroup.conversation_id`s in `org_id`) | External-effect action: verifies `student_id` is an active `MEMBER` or `PRESIDENT` of `org_id` and every group is active & belongs to `org_id`; loops `conversation_ids` calling `MessagingEngineClient.add_member(cid, target_user_id)` (idempotent) + `MessagingEngineClient.set_member_role(cid, target_user_id, "manager")`! |

### 4.4 Pillar 4 — Unified Member → President Approval Handoff (1 Action)

| `type` | Required Authority | Payload Fields (`extra="forbid"`) |
| --- | --- | --- |
| `submit_president_request` | Active `personal_assistant.use` on `org_id`, caller is **NOT** Real `PRESIDENT` and **NOT** org-owning `ADMIN` (`already_authorized`) | `reason`: trimmed non-blank str (`1..500` chars, `<= 1500` UTF-8 bytes); `requested_action`: strict discriminated union (`extra="forbid"` on every variant) of **4 allowlisted inner payloads**:<br>1. `PublishActivityRequestPayload { type: "publish_activity", activity_id: int (>=1), expected_version: str (non-blank), create_group: bool = True }`<br>2. `GrantPowerRequestPayload { type: "grant_org_member_powers", preset_id?: str, powers?: list[str], expires_at?: datetime (> now + 60s) }` *(same `mode="add"` validation rules as §4.3; always targets the **requester themselves** — caller CANNOT pass `student_id`!)*<br>3. `GroupLeaderRequestPayload { type: "add_org_group_leader", conversation_ids: list[str] (1..10 distinct UUIDs) }` *(always targets the **requester themselves**!)*<br>4. `PostNoticeRequestPayload { type: "post_group_notice", conversation_ids: list[str] (1..10 distinct UUIDs), title?: str (1..120 chars, <=360 B), text: str (1..2000 chars, formatted <=7600 B), save_as_knowledge: bool = False, knowledge_topic?: str (1..120), knowledge_statement?: str (1..1000), knowledge_activity_id?: int (>=1) }` |

**Exact Caller Eligibility, Validation & Execution Semantics of `submit_president_request`:**
1. **Caller eligibility matrix:**
   - **Real `PRESIDENT`:** rejected at dry-run (`already_org_president` — execute directly).
   - **Org-owning `ADMIN`:** rejected at dry-run (`already_authorized` — org-owning Admin already holds all operational powers and `can_manage_org_members`; none of the 4 allowlisted inner actions requires President-only escalation for an Admin).
   - **Non-org-owning platform `ADMIN`** (`permission_service.py:226-246`, holds all operational powers with `can_manage_members=False`): `publish_activity`, `grant_org_member_powers`, and `post_group_notice` reject with `already_authorized`; `add_org_group_leader` is allowed **only if** the caller has a linked `Student` profile and is not yet a Messaging `manager` of the target group(s) (otherwise rejected with `student_profile_required`).
   - **Acting `PRESIDENT`:** already inherits all operational powers (`publish_activity`, `post_group_notice`, all catalog powers), so `publish_activity`, `grant_org_member_powers`, and `post_group_notice` reject with `already_authorized`; **`add_org_group_leader` IS allowed** when the Acting President is not yet a Messaging `manager` of target org group(s) (requires their `Student` profile, which every `OrganizationRole` holder has).
   - **Delegated `MEMBER` (with `>= 1` power):** may submit any of the 4 inner actions for capabilities/group-leader roles they do not currently hold (requires their `Student` profile for `grant_org_member_powers` and `add_org_group_leader`).
2. **Two-phase dry-run validation (`POST /ai-tools/v2/proposals/validate`):**
   - Resolves the org's active Real `PRESIDENT` (`role == PRESIDENT, is_acting == False, is_active == True`, deterministic tie-break `ORDER BY assigned_at DESC NULLS LAST, id DESC`); if none exists → `ProposalValidationErrorItem(code="no_real_president", ...)`.
   - Translates `requested_action` into the canonical concrete `V2Action` for the Real President:
     - `publish_activity` → `PublishActivityAction(activity_id=..., expected_version=..., create_group=...)`
     - `grant_org_member_powers` → `UpdateOrgMemberPowersAction(student_id=requester_student.id, mode="add", preset_id=..., powers=..., expires_at=...)`
     - `add_org_group_leader` → `AddOrgGroupLeaderAction(student_id=requester_student.id, conversation_ids=...)`
     - `post_group_notice` → `PostGroupNoticeAction(...)`
   - Runs **two-phase dry-run validation of that concrete inner action AS THE REAL PRESIDENT**:
     - Verifies activity is `DRAFT`, groups belong to `org_id`, powers are valid catalog IDs not already all held by requester, and — for `post_group_notice` — verifies the **Real President** is currently a Messaging `manager` of every target `conversation_id` (if not → `ProposalValidationErrorItem(code="president_not_group_leader", ...)`).
   - Populates `hydrated_entities` for the outer `submit_president_request` proposal `p1` (so the member's own confirmation card renders rich activity/group/student/preset names!). Outer `p1` sets `expected_versions = {}` (because `p1` only creates `p2`).
   - Phase B calls AI Engine **`GET /v1/proposals/member-requests/open-count?org_id=<org_id>&requested_by_user_id=<caller.id>`** (scope `proposals:read`); if `open_count >= limit` (`5`) → `ProposalValidationErrorItem(code="request_limit_reached", ...)`. (AI Engine's advisory-locked check in `POST /v1/proposals/member-request` remains the authoritative concurrency gate at execution time.)
3. **Execution on Member's Approve tap (`p1`):**
   - Re-resolves active Real `PRESIDENT` (`no_real_president` failure if org no longer has one).
   - Re-runs fresh dry-run of the concrete inner action as the Real President to obtain fresh **`expected_versions`** (e.g., `{"105": "act-..."}` keyed by `str(activity_id)`, matching `personal_assistant_executor.py:594`) and **`hydrated_entities`** for the President's inbound proposal `p2`!
   - Lazily provisions the Real President's Personal DM via `_ensure_personal_dm_for_user(president_user)` (extracted from `open_personal_dm`, idempotent, zero caller-session gate).
   - Calls AI Engine **`POST /v1/proposals/member-request`** (idempotent on `source_proposal_id = f"{proposal_id}:{revision}"`, which atomically acquires a transaction-scoped advisory lock in AI Engine for the `<= 5` cap, persists `p2`, and enqueues `'personal_dm_inbound_card'` in the same PostgreSQL TX!).
   - Commits `ai_approval_receipts` for `p1` with `execution_result.handed_off_proposal_id = str(p2.proposal_id)`.
4. **When the Real President taps Approve or Decline (`decision="cancel"`) on `p2`:**
   - **Approve:** Standard 3-step `decide_proposal` executes the concrete inner action under the President's C6/C7/C10 guarantees (including optimistic `expected_versions` check — if the draft activity changed after member submission, returns standard `409 stale_activity`!) and calls `finalize-decision` → AI Engine enqueues confirmations for **BOTH** `owner_user_id` (President) and `requested_by_user_id` (member, referencing member's `source_proposal_id`, never `p2`!).
   - **Decline (`decision="cancel"`):** Core commits the cancel receipt AND — whenever `begin_data.origin == "member_request"` — **MUST call `POST /v1/proposals/{p2}/finalize-decision`** with `{ decision: "cancel", variant: None, execution_status: "cancelled", receipt_id: cancel_receipt.id, content_hash: cancel_hash, ... }` (setting `ai_synced_at` only on 200 so the unsynced receipt sweep reconciles transient blips!) → AI Engine transitions `receipt_id` and enqueues the requesting member's `"Declined by President"` DM notification!

---

## 5. Bundle Composition Rules & Authorization Overlay (`CAMS` & `campusly-ai-engine`)

### 5.1 Bundle Composition (`canonicalize_v2_actions`)
Enforced identically in `CAMS` and `campusly-ai-engine` (`1..10` actions, same `org_id`):
1. `create_activity_bundle`: **sole action** (`len == 1`).
2. `post_group_notice`: **sole action** (`len == 1`).
3. `submit_president_request`: **sole action** (`len == 1`).
4. **Pure Core-DB actions** (all other V2 activity/session/window/volunteer actions + `add_org_member`, `update_org_member_powers`, `update_org_member_title`, `remove_org_member`, `assign_acting_president`, `revoke_acting_president`): freely bundleable `1..10` inside one Core PostgreSQL transaction.
5. **External Group-Ops actions** (`answer_group_escalation`, `resolve_group_conflict`, `dismiss_group_escalation`, `add_group_knowledge`, `update_group_knowledge`, `remove_group_knowledge`, `add_org_group_leader`): bundleable `1..10` with each other, **NEVER** mixed with Pure Core-DB actions in one proposal (`422 mixed_execution_bundle`).

### 5.2 Action Authorization & Mid-Flight Revocation Overlay (`_overlay_revocation_on_proposal`)
- Extend `required_power_for_action` (or paired `required_authorization_for_action`) in BOTH `CAMS/app/services/personal_assistant_executor.py` and `campusly-ai-engine/src/campusly_ai/agents/personal_dm_run.py` so ALL 27 actions map cleanly (zero `ValueError` on V3-M2 actions!):
  - `post_group_notice` → operational power `"group_notice.send"`
  - `answer_group_escalation`, `resolve_group_conflict`, `dismiss_group_escalation`, `add_group_knowledge`, `update_group_knowledge`, `remove_group_knowledge` → operational power `"group_assistant.manage"`
  - `add_org_member`, `update_org_member_powers`, `update_org_member_title`, `remove_org_member`, `add_org_group_leader` → governance sentinel `"org.manage_members"` (checked via `PermissionService.can_manage_org_members` in Core / `org.can_manage_members` in AI Engine)
  - `assign_acting_president`, `revoke_acting_president` → governance sentinel `"org.real_president"` (checked via real-President check in Core / `org.can_manage_acting_presidents` in AI Engine)
  - `submit_president_request` → caller holds active `personal_assistant.use` on `org_id` (and is not already Real President/Admin).
- In `CAMS` `_overlay_revocation_on_proposal`: populate `missing_powers` with any missing operational power OR missing governance sentinel (`"org.manage_members"` / `"org.real_president"`) so `<PersonalProposalCard>` immediately disables Approve on mid-flight revocation!

---

## 6. Additive DTO Extensions (Lockstep Across `CAMS` & `campusly-ai-engine`)

### 6.1 `HydratedEntities` (strict `extra="forbid"`, all new lists default `[]`)
```json
{
  "activities": [],
  "sessions": [],
  "students": [],
  "groups": [
    {
      "group_id": "11111111-2222-4333-8444-555555555555",
      "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
      "name": "Python Workshop Group",
      "activity_id": 101,
      "assistant_enabled": true,
      "member_count": 48
    }
  ],
  "escalations": [
    {
      "id": 19,
      "group_id": "11111111-2222-4333-8444-555555555555",
      "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
      "kind": "question",
      "topic": "Laptops",
      "summary": "Do we need to bring laptops?",
      "message_seq": 42
    }
  ],
  "knowledge_items": [
    {
      "id": 42,
      "group_id": "11111111-2222-4333-8444-555555555555",
      "conversation_id": "550e8400-e29b-41d4-a716-446655440000",
      "topic": "Venue",
      "statement": "Engineering Hall B201"
    }
  ],
  "org_members": [
    {
      "student_id": 42,
      "display_title": "Media Lead",
      "is_acting_president": false,
      "direct_powers": ["activity.create", "activity.edit"],
      "effective_powers": ["activity.create", "activity.edit", "activity.read_internal"]
    }
  ],
  "presets": [
    {
      "id": "event_manager",
      "label": "Event Manager",
      "direct_powers": ["activity.create", "activity.edit", "activity.publish", "attendance.manage", "volunteer.manage", "registration.review", "group_assistant.manage", "group_notice.send"],
      "effective_powers": ["activity.create", "activity.edit", "activity.publish", "activity.read_internal", "attendance.manage", "attendance.read_stats", "group_assistant.manage", "group_notice.send", "registration.read", "registration.review", "volunteer.manage"]
    }
  ]
}
```
*(Note: `member_count` is `int | None` — `null` when unavailable or non-member. `org_members` and `presets` are populated by Core Phase A whenever a proposal includes `add_org_member`, `update_org_member_powers`, `update_org_member_title`, `remove_org_member`, `assign_acting_president`, `revoke_acting_president`, or `submit_president_request(grant_org_member_powers)`, giving `<PersonalProposalCard>` exact baseline powers and preset expansions for deterministic `+ Added` / `− Removed` diffs with zero extra H5 fetches!)*

### 6.2 `ProposalExecutionResultOut` (strict `extra="forbid"`, all new fields default empty/`null`)
Existing V2 fields (`summary`, `activity_id`, `activity_status`, `created_session_ids`, `created_window_ids`, `assigned_volunteer_student_ids`, `group_conversation_id`) preserved verbatim, plus:
- `delivered_groups: list[GroupDeliveryItemOut] = []` (`{ "group_id": str, "conversation_id": str, "name": str, "message_id": str | None = None, "seq": int | None = None, "knowledge_saved": bool | None = None, "knowledge_item_id": int | None = None, "knowledge_error": str | None = None }`):
  - **Exact 3-state `knowledge_saved` contract:** `null` when knowledge save was NOT requested (`save_as_knowledge == False`) OR target group has `assistant_enabled == False` (skipped by design, warned at dry-run); `true` when saved (`knowledge_item_id` populated); `false` ONLY when knowledge save was attempted on an assistant-enabled group and failed (`knowledge_error` populated).
  - **Multi-action bundle ordering:** Entries append in deterministic action-execution order (multiple actions targeting the same group emit separate entries preserving each action's `message_id`/`seq`).
- `failed_groups: list[GroupDeliveryErrorOut] = []` (`{ "group_id": str, "conversation_id": str, "name": str, "error_code": str, "error": str }`)
- `affected_student_ids: list[int] = []`
- `closed_escalation_ids: list[int] = []`
- `closed_conflict_ids: list[int] = []`
- `knowledge_item_ids: list[int] = []`
- `handed_off_proposal_id: Optional[str] = None`
- `follow_up_suggestions: list[str] = Field(default_factory=list, max_length=3)` (each `<= 80` chars; populated by Core Step 2 when `create_activity_bundle` with `variant == "publish"`, `publish_activity`, `update_activity`, `update_session`, or `create_attendance_window` succeeds, caller holds `group_notice.send`, and `org_id` has `>= 1` active `MessagingGroup` — e.g. `["Notify org groups about Python Workshop"]`, zero HTTP inside DB TX — converted by AI Engine to `PersonalSuggestion` objects in `run_personal_dm_confirmation`!)

### 6.3 `ProposalDetailOut` & `AIBeginDecisionOut` (strict `extra="forbid"`, additive defaults)
Add **4 new fields** to BOTH `ProposalDetailOut` AND `AIBeginDecisionOut` (populated from `proposals` table in AI Engine, proxied verbatim by Core, and preserved by `_fallback_proposal_from_receipt` when Step 3 finalize blips!):
- `origin: Literal["self", "member_request"] = "self"`
- `requested_by_user_id: Optional[str] = None`
- `requested_by_name: Optional[str] = None`
- `request_reason: Optional[str] = None`
*(Existing Core-only `missing_powers: list[str] = []` continues to be overlaid on `ProposalDetailOut` per §5.2.)*

---

## 7. Two-Phase External Execution, Retry Safety & Honest Partial Delivery (`CAMS`)

For **Sole Group Notice**, **Sole Member Request**, and **External Group-Ops** proposals:
1. **Zero DB TX across network:** Core NEVER holds a PostgreSQL DB transaction open during Messaging Engine or AI Engine HTTP calls.
2. **Pre-flight verification (split to prevent TOCTOU AND zero DB TX across HTTP!):**
   - **Step 2a (short DB read TX, then close):** Recompute & compare C7 `content_hash`, verify `PermissionService` / `can_manage_org_members` / real President / active org & `MessagingGroup` rows, check existing `ai_approval_receipts` for idempotent replay (`idempotency_key = f"{proposal_id}:{revision}:{variant}"`).
   - **Step 2b (live Messaging role/membership pre-flight OUTSIDE DB TX, BEFORE any AI Engine or Messaging write!):**
     - Because `campusly-messaging` `Store.Send` checks membership only (not `manager` role) and AI Engine Leader Panel routes trust Core's JWT without re-checking Messaging membership, Core MUST re-verify live membership via `list_all_members_as_service` BEFORE performing the first write:
       - `post_group_notice`: verify caller is STILL a live Messaging `manager` of **every** target `conversation_id` (fail closed with `not_group_leader` → `revert_to_pending=True`, zero messages sent!).
       - All 6 Pillar 2 Group-Ops actions (`answer_group_escalation`, `resolve_group_conflict`, `dismiss_group_escalation`, `add/update/remove_group_knowledge`): verify caller is STILL a live Messaging member (`can_manage_assistant == True`) of **every** target group BEFORE calling AI Engine or Messaging (fail closed with `not_group_member` → `revert_to_pending=True`, zero writes!).
       - `submit_president_request(post_group_notice)`: re-verify the active Real President is STILL a live Messaging `manager` of every target `conversation_id` before creating `p2`.
     - If Messaging is transiently unreachable (`5xx`/timeout) during Step 2b, abort before any write with `transient_upstream_unavailable` → `revert_to_pending=True` (no receipt written!).
3. **Zero-side-effect revert rule (`revert_to_pending=True`):**
   - Extend `PersonalAssistantService.decide_proposal` (`personal_assistant_service.py:1041-1052`) so `should_revert = True` whenever `exc.receipt is None` (ZERO external mutations have occurred) AND `exc.code in ("permission_denied", "not_group_leader", "not_group_member", "transient_upstream_unavailable")` (403 or transient 503).
   - **CRITICAL:** Core MUST NOT insert a failed `ai_approval_receipts` row when reverting to pending (otherwise Step 0 receipt replay would block subsequent retries!).
4. **Execute external HTTP calls with deterministic Schema-v6-safe idempotency keys:**
   - **`post_group_notice`:** loop `conversation_ids` calling `send_message_as_human(..., client_key=f"notice-{proposal_id}-r{revision}-{cid}", metadata=org_notice_meta)`. If send succeeds and `save_as_knowledge == True` and `group.assistant_enabled`, call AI Engine `POST /v1/groups/{group.id}/knowledge` (`client_key=f"notice-kb-{proposal_id}-r{revision}-{group.id}"`, `author_sub=f"human:{caller.id}"`). Record `knowledge_saved=True/False`, `knowledge_item_id`, or `knowledge_error` on that group's `GroupDeliveryItemOut` (a knowledge sync failure after a delivered notice does NOT move the group into `failed_groups`, because the notice WAS delivered; it records `knowledge_saved: false, knowledge_error: ...` and mentions it in `summary`!).
   - **`answer_group_escalation`:** call AI Engine `POST /v1/groups/{group_id}/escalations/{escalation_id}/answer` FIRST (`idempotency_key=f"esc-ans-{proposal_id}-r{revision}-{escalation_id}"`, `actor_id=caller.id`). If `/answer` fails before modifying state → zero group message sent (transient 503 → `revert_to_pending=True`, permanent 404/409/422 → `execution_status="failed"`). Once `/answer` succeeds (returning `message_seq` & optional `knowledge_item_id`), if `post_reply_to_group == True`, call `send_message_as_human` on `group.conversation_id` (`client_key=f"esc-ans-{proposal_id}-r{revision}-{escalation_id}"`, `reply_to_seq=answer_out.message_seq`). If chat send fails after `/answer` succeeded → `execution_status="succeeded"` with `closed_escalation_ids=[escalation_id]`, `failed_groups=[{..., error_code, error}]`, and explicit partial-delivery summary so the organizer knows the escalation was closed but the group reply failed to post.
   - **`resolve_group_conflict`:** call AI Engine `POST /v1/groups/{group_id}/conflicts/{conflict_id}/resolve` FIRST (JWT `actor_id=caller.id`, `idempotency_key=f"conf-res-{proposal_id}-r{revision}-{conflict_id}"`), then optional `send_message_as_human` (`client_key=f"conf-clar-{proposal_id}-r{revision}-{conflict_id}"`) with identical partial-delivery honesty.
   - **`dismiss_group_escalation` / `add_group_knowledge` / `update_group_knowledge` / `remove_group_knowledge`:** call AI Engine Leader Panel endpoints (JWT `actor_id=caller.id`, passing `client_key=f"kb-add-{proposal_id}-r{revision}-{action_index}-{gid}"` on `add_group_knowledge` and `client_key=f"kb-upd-{proposal_id}-r{revision}-{action_index}-{item_id}"` on `update_group_knowledge` so crash retries return `200 OK` idempotently); record `closed_escalation_ids` / `knowledge_item_ids` / per-group failures honestly.
   - **`add_org_group_leader`:** loop `conversation_ids` calling `add_member` + `set_member_role("manager")` (both idempotent in Messaging); record promoted groups in `delivered_groups` (`message_id=None, seq=None`) and failures in `failed_groups`.
   - **`submit_president_request`:** re-resolve Real President + compute fresh inner `expected_versions`/`hydrated_entities` → `_ensure_personal_dm_for_user(president_user)` → `AIEngineClient.create_member_request_proposal(source_proposal_id=f"{proposal_id}:{revision}", ...)`.
5. **Commit `ai_approval_receipts` (short write TX):**
   - If **zero** side effects succeeded and failure is non-transient → record `execution_status = "failed"` with `failed_groups` / `error_code`.
   - If **all or some** side effects succeeded → record `execution_status = "succeeded"` with exact `delivered_groups[]`, `failed_groups[]`, `knowledge_item_ids[]`, `closed_escalation_ids[]`, `closed_conflict_ids[]`, and honest `summary`.
6. **Step 3 `finalize-decision`:** Exact same flow + unsynced receipt sweep as V2 (including syncing `decision="cancel"` receipts for `origin == "member_request"` proposals!).

---

## 8. Conformance & Verification Checklist (`V3-M2a` + `V3-M2b` + `V3-M2-UI`)

1. **Migration `0005` (`campusly-ai-engine`):** Upgrades cleanly off `0004_v2_personal_assistant`; `knowledge_items.client_key` partial unique index prevents duplicate knowledge on retry; multiple `origin='member_request'` proposals coexist simultaneously with an active `origin='self'` draft for the same `owner_user_id`; two active `origin='self'` proposals for the same owner are still blocked by `uq_proposals_active_owner`.
2. **Multi-group notice (`post_group_notice`):** Organizer with `group_notice.send` + Messaging `manager` broadcasts to 3 org groups in one tap → 3 human messages arrive with valid Schema v6 `client_key` (`notice-...`) and `org_notice` metadata, zero V1 `leader_run` double-extraction, idempotent knowledge saved via `group_id = MessagingGroup.id` on assistant-enabled groups; CJK multibyte text exceeding 7,600 UTF-8 bytes is rejected cleanly at dry-run; simulated failure on 1 of 3 groups records `delivered_groups` (2) + `failed_groups` (1) honestly.
3. **Messaging rule enforcement:** Member with `group_notice.send` who is NOT a `manager` of Group B gets structured `not_group_leader` from Phase B dry-run → submits `submit_president_request(add_org_group_leader)` → Real President approves → member is now Messaging `manager` of Group B → retries `post_group_notice` and succeeds!
4. **Zero-hop Group Ops:** Member with `group_assistant.manage` lists open escalations & conflicts across 2 org groups in Personal DM, answers a question (close-first returning `message_seq`, replying with `reply_to_seq` + knowledge saved + zero orphan on 409/422), resolves a conflict, updates knowledge including explicit `activity_id: null` clearing (identical C7 hash across Core & Engine), and adds knowledge to 2 groups without opening Leader Panel.
5. **Conversational Org Delegation:** Real President lists org team/audit, adds member with preset + expiry, updates powers (`replace`, `add`, `revoke`, `+ Added`/`− Removed`), revokes Acting President + removes member in **one genuinely atomic Core-DB transaction** (verified via mid-bundle rollback test); Acting President & Members get `403` on all delegation writes; org-owning Admin gets `403` on `assign/revoke_acting_president`.
6. **End-to-end Member → President Handoffs (all 4 allowlisted kinds):**
   - `Activity Drafter` drafts activity → submits `publish_activity` request → lazily provisions President DM → President's own in-progress `self` draft stays untouched → `'personal_dm_inbound_card'` posts card → President approves → activity published + **both** President and Drafter receive distinct, non-colliding DM confirmations (Drafter's confirmation references `p1`, never President's `p2`!).
   - Member submits `grant_org_member_powers(group_notice.send)` → President approves → additive grant preserves member's existing `attendance.manage` power!
   - President taps **Decline** (`decision="cancel"`) on a request → Core syncs cancel receipt to `finalize-decision` → zero Core write + member receives `"Declined by President"` DM notification!
   - Anti-spam cap under concurrency: advisory-locked count enforces max 5 open `member_request` proposals per `(requester, org_id)` (`409 request_limit_reached`); cross-org, self-President, or Admin requests rejected cleanly.
   - `PersonalDm` deletion/removal notifies affected open `member_request` requesters instead of silently dropping their requests.
