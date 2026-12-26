# Personal Assistant Command Center: Multi-Group Notices, Zero-Hop Group Ops, Conversational Delegation & Member→President Handoffs — Design (AI Engine v3, Phase 2)

**Date:** 26 December 2026
**Status:** Frozen for **V3-M2-M0** contract baseline (extends [V3 Phase 1 Org Members & Dynamic Powers Design](2026-12-25-v3-org-members-and-powers-design.md) and [V2 Personal Assistant Design](2026-12-23-personal-assistant-v2-design.md))
**Base branch:** `development` (`7011ad5` in `campusly-ai-engine` after `v3-m1-verified` at `be4b505`, `4dd967a3` in `CAMS`, `01ff300` in `cams-h5`)
**Companion contracts & guides:**
- [Core Command Center & Member-Request Contract (`V3-M2`)](../contracts/core-command-center-v3-m2.md)
- [Core Org Members & Dynamic Powers Contract (`V3-M1`)](../contracts/core-org-powers-v3.md)
- [AI Engine HTTP API & Metadata Contract §5.8](../contracts/engine-api.md)
- [V3-M2 Architectural Decisions (ADR)](../decisions/v3-m2-command-center.md)
- [Parallel Frontend Implementation Guide (`cams-h5`)](../guides/frontend-v3-m2-command-center-guide.md)

---

## 1. Intent and Product Thesis

**V3-M1** (`v3-m1-verified`) gave organizations a clean 2-tier hierarchy (`PRESIDENT` + Acting Presidents + Org `MEMBER`s), a dynamic `POWER_CATALOG` with 4 UX presets, Core-authoritative Group Assistant access, and a Scoped Personal Assistant DM.

**V3-M2** turns the Personal Assistant DM into a true **single organizer command center** so presidents and delegated members stop bouncing across scattered groups, Leader Panels, and admin pages:

1. **Multi-Group Approved Notices (`group_notice.send`):** Draft one notice in Personal DM, refine it conversationally (`r1 → r2`), review the exact list of `1..10` target org groups with member counts, and publish to all of them in **one click** — strictly honoring base `campusly-messaging` rules (posted as the human organizer into groups where they are a Messaging `manager`, looped with per-group `client_key` idempotency and honest per-group delivery status), with an optional `save_as_knowledge` toggle for assistant-enabled target groups.
2. **Zero Group-Hopping for Group Knowledge, Escalations & Conflicts (`group_assistant.manage`):** Query all open student questions, unresolved conflicts, and active group knowledge across authorized org groups right inside Personal DM — and answer questions, resolve conflicts, dismiss stale escalations, or teach `1..10` group assistants new facts in one tap without ever opening each group's Leader Panel.
3. **Conversational Org Delegation (Governance-Gated):** Inspect the org team, active powers, and audit history from Personal DM, and add/remove members, edit cosmetic titles, grant/replace/revoke powers (with clear `+ Added` / `− Removed` diffs), promote org members to Messaging group leaders (`add_org_group_leader`, gated by `can_manage_org_members` — Real `PRESIDENT` or org-owning `ADMIN`), and appoint/revoke Acting Presidents (strictly Real student `PRESIDENT` only) through 1-tap approval cards.
4. **Unified Member → President Approval Handoff (Never a Dead End):** Whenever a delegated member hits a missing base permission or lacks Messaging leader access in a target org group — e.g., an `Activity Drafter` finished a draft and needs `activity.publish`, a member lacks `group_notice.send`, or a member isn't yet a Messaging `manager` of `Robotics Workshop Group` — their Personal Assistant offers a 1-tap **"Ask President"** card. Approving it delivers an independent 1-tap approval card straight into the **Real President's Personal DM** (without clobbering the President's own draft!), and notifies the requesting member as soon as the President taps **Approve** or **Decline**.

---

## 2. Scope, Non-Goals, and Anti-Goals

### 2.1 In Scope for V3-M2

1. **Pillar 1 — Multi-Group Approved Notices:**
   - Register `group_notice.send` in `CAMS` `POWER_CATALOG` (implies `activity.read_internal`; included in `event_manager` preset; **zero `CAMS` DB migration**).
   - Add `MessagingEngineClient.send_message_as_human(...)` in `CAMS` using `MessagingTokenMinter.mint_human_token(user_id, scopes="send")`.
   - New read tool `list_org_groups(org_id)` returning active org-bound groups (`messaging_groups.org_id == org_id, status == 'active'`), distinct `group_id` (`MessagingGroup.id`) and `conversation_id` (`MessagingGroup.conversation_id`), `name`, `assistant_enabled`, linked activities, live human member count, `caller_is_member`, `caller_role`, `can_post_notice`, and `can_manage_assistant`.
   - New sole-action proposal `post_group_notice` (`1..10` target org groups where caller holds `group_notice.send` AND is a Messaging `manager`), Schema-v6-compliant deterministic `client_key = f"notice-{proposal_id}-r{revision}-{conversation_id}"`, UTF-8 byte-bounded text (`<= 7600` UTF-8 bytes formatted), compact `metadata: { v: 1, kind: "org_notice", skipKnowledgeExtraction: true, ... }`, honest per-group `delivered_groups[]` + `failed_groups[]` receipt reporting, and optional idempotent `save_as_knowledge` sync to assistant-enabled target groups.
   - 3-layer V1 double-extraction guard in `campusly-ai-engine` (`intake/triggers.py`, `intake/handler.py`, `agents/leader_run.py`) ignoring messages with `metadata.kind == "org_notice"` or `metadata.skipKnowledgeExtraction == true`.
   - Post-activity-edit follow-up chip in Personal DM: after approving `create_activity_bundle` (publish variant), `update_activity`, `update_session`, `publish_activity`, or `create_attendance_window`, Core populates `ProposalExecutionResultOut.follow_up_suggestions` when caller holds `group_notice.send` and the org has active groups, and AI Engine converts them into `PersonalSuggestion` quick-reply chips on the confirmation reply.

2. **Pillar 2 — Zero-Hop Group Knowledge, Escalations & Conflicts:**
   - Read tools in Personal DM (filtered strictly to org groups where caller is authorized via `group_assistant.manage` or Messaging `manager` + active group membership):
     - `list_org_escalations(org_id, group_id?, status="open")` (reads AI Engine's local `escalations` & `knowledge_items` tables after verifying authorized `group_id`s from Core).
     - `list_group_knowledge(org_id, group_id?, q?)` (reads AI Engine's local active `knowledge_items` across authorized org groups).
   - New AI Engine `Core -> AI` endpoints `POST /v1/groups/{group_id}/escalations/{escalation_id}/answer` (idempotent close-first endpoint returning `message_seq` + `knowledge_item_id` under strict lock order `groups -> knowledge_items -> escalations`) and `GET /v1/groups/{group_id}/escalations/{escalation_id}`, plus `client_key` idempotency on `POST /v1/groups/{group_id}/knowledge`.
   - New proposal actions (`group_assistant.manage`):
     - `answer_group_escalation` (close-first via AI Engine `/answer`, then default `post_reply_to_group: true` human reply via `send_message_as_human` with `reply_to_seq = message_seq`, or optional close/save without posting)
     - `resolve_group_conflict` (`choose_item` | `confirm_core` via AI Engine + optional group clarification message when caller is a group member)
     - `dismiss_group_escalation`
     - `add_group_knowledge` (`1..10` assistant-enabled org groups — teach multiple group assistants without spamming chat!), `update_group_knowledge`, `remove_group_knowledge`

3. **Pillar 3 — Conversational Org Delegation (Governance-Gated):**
   - Core `/ai-tools/v2/*` read endpoints: `GET /ai-tools/v2/orgs/{org_id}/groups`, `GET /ai-tools/v2/orgs/{org_id}/members`, `GET /ai-tools/v2/orgs/{org_id}/power-audit`, `GET /ai-tools/v2/power-catalog` (plus additive `can_manage_members` and `can_manage_acting_presidents` flags on `OrganizerOrgContext` / `PersonalDmOrgOut`).
   - New proposal actions (`can_manage_org_members` — Real `PRESIDENT` or org-owning `ADMIN` — for member/power/title/group-leader ops; strictly Real student `PRESIDENT` only for `assign_acting_president`/`revoke_acting_president` matching `CAMS/app/api/dependencies/auth.py:395-432` `require_real_president_of_org` used by `organizations.py:254-370`):
     - `add_org_member` (student disambiguated via `Name · University ID · Dept` chips!)
     - `update_org_member_powers` (supports `mode: "replace" | "add" | "revoke"`, optional `preset_id` or explicit `powers[]` with `expires_at`, renders `+ Added` / `− Removed` diff!)
     - `update_org_member_title`
     - `remove_org_member` (bundleable with `revoke_acting_president`!)
     - `assign_acting_president` / `revoke_acting_president`
     - `add_org_group_leader` (adds/promotes an active org member to Messaging `manager` in `1..10` active org-bound groups using Messaging service `members:write` — zero Messaging schema changes!)

4. **Pillar 4 — Unified Member → President Approval Handoff:**
   - Append-only `campusly-ai-engine` migration **`0005_v3_m2_command_center`** off `0004_v2_personal_assistant`:
     - Adds `origin` (`'self' | 'member_request'`), `requested_by_user_id`, `requested_by_name`, `request_reason`, `source_proposal_id` to `proposals`.
     - Narrows `uq_proposals_active_owner` to `WHERE origin = 'self' AND status IN ('pending_approval', 'executing')` so incoming member requests **never** clobber the President's own conversational draft!
     - Adds `idx_proposals_member_request_open` (anti-spam cap `<= 5` pending requests per `(requested_by_user_id, org_id)`) and `uq_proposals_source_proposal_id` (idempotent handoff).
     - Extends `runs.ck_runs_kind` with `'personal_dm_inbound_card'`.
   - New sole-action member proposal `submit_president_request` supporting 4 strictly allowlisted inner requests:
     1. `publish_activity` (Draft activity in `org_id`)
     2. `grant_org_member_powers` (additive `update_org_member_powers(mode="add")` for the requester themselves)
     3. `add_org_group_leader` (add/promote requester to Messaging `manager` in `1..10` active org-bound groups)
     4. `post_group_notice` (ask Real President to review & post a drafted notice to `1..10` active org groups the President leads)
   - Lazy Real President DM provisioning in Core (`_ensure_personal_dm_for_user`) if the President hasn't opened Personal Assistant DM yet.
   - Dual-DM outcome notifications: when the Real President taps **Approve** (`succeeded`/`failed`), AI Engine notifies both the President and the requesting member (referencing the member's own `source_proposal_id`, never the President's `p2`); when the Real President taps **Decline** (wire `decision="cancel"` — zero Core DB migration on `ai_approval_receipts`!), Core syncs the cancel receipt to `finalize-decision`, the President's card transitions to `Declined`, and AI Engine notifies the requesting member in their Personal DM!

5. **Frontend (`cams-h5` — `V3-M2-UI`, parallel off V3-M2-M0 guide):**
   - Parse `metadata.kind === 'org_notice'` on human messages in `chat.repository.api.ts` and render a subtle **"✦ Official Notice · `<Org>`"** pill badge in `message-bubble.vue` (no duplicate title header).
   - Render structured previews in `<PersonalProposalCard>` for all 15 new V3-M2 actions, `+ Added` / `− Removed` power diffs (driven by hydrated `org_members` & `presets`), multi-group chip summaries, honest partial-delivery results (`Delivered to 3/4 groups · 1 failed`), and **`Request from <Name>`** banner + **`Decline`** / **`Declined`** labels for `origin === 'member_request'` cards.
   - Add power-aware starter chips for `group_notice.send`, `group_assistant.manage`, and `can_manage_members`, plus mock fixtures for every V3-M2 flow.

### 2.2 Explicit Non-Goals (Kept in Pipeline for V3-M3 / V3-M4)

- Application Review & Smart Triage Copilot (`batch_review_registrations`) → pipeline (`V3-M3`).
- Event-Day Ops (`mark_attendance_manual`, Special Checks via chat, blocks, CSV export, contextual `✦ Ask Assistant` buttons, parallel DM prefetch, CJK time parser) → pipeline (`V3-M3`).
- Team Mode UI revival & `team.manage` → pipeline (`V3-M4`).
- Poster / Flyer / WeChat blurb multimodal extraction → pipeline (`V4`).
- Broadcasting to non-org groups (`messaging_groups.org_id IS NULL`) or cross-org broadcasts in a single proposal.
- Changes to frozen `campusly-messaging-engine` Schema v6 (`f8-verified`) or `CAMS` PostgreSQL schema (zero `CAMS` Alembic migration needed in V3-M2!).

### 2.3 Anti-Goals (Failure Even If It "Works")

- **Bypassing Messaging membership/leader rules on notices:** Core MUST NEVER impersonate an agent or silently auto-join a member to post `post_group_notice` into a group they do not lead. Missing leader access MUST route through `submit_president_request(add_org_group_leader)`.
- **Clobbering the President's own draft:** An incoming `member_request` card MUST NEVER supersede, overwrite, or lock the Real President's active `origin='self'` conversational draft.
- **Mixed DB + network transactions:** Core MUST NEVER hold a PostgreSQL transaction open across Messaging Engine or AI Engine HTTP calls, and MUST NEVER mix Core-DB mutations with external Messaging/AI side effects inside a single proposal bundle.
- **Double-extracting posted notices:** A leader notice posted via `post_group_notice` or `answer_group_escalation` MUST NEVER trigger V1 `leader_run` knowledge extraction.
- **Silent partial-delivery lies:** If `post_group_notice` delivers to 3 of 4 groups and 1 fails, the receipt and UI MUST explicitly report both `delivered_groups` and `failed_groups` (with deterministic per-group `client_key` idempotency).
- **Privilege escalation via Member Request:** A member MUST NEVER be able to submit a request targeting another organization, requesting `PRESIDENT` / `Acting President` status, removing/modifying another member's powers, or touching non-org groups/DMs.

---

## 3. Architecture & Proposal Flow Diagrams

### 3.1 Unified Member → President Approval Handoff Lifecycle

```mermaid
sequenceDiagram
  participant M as Member (cams-h5)
  participant C as Core (CAMS)
  participant AI as AI Engine
  participant MSG as Messaging v6
  participant P as Real President (cams-h5)

  M->>MSG: "Publish my Python Workshop draft"
  MSG->>AI: F8 event (agent:pa-member)
  AI->>C: GET /ai-tools/v2/users/member/context + dry-run validate
  Note over AI: Member lacks activity.publish -> drafts submit_president_request
  AI->>MSG: Proposal Card (origin=self: "Ask President Chandra to publish...")
  M->>C: POST /proposals/{p1}/decisions (approve)
  C->>AI: begin-decision(p1)
  C->>C: Verify real President + dry-run inner action as President + ensure President DM
  C->>AI: POST /v1/proposals/member-request (owner=president, origin=member_request)
  AI->>MSG: Enqueue & post inbound Proposal Card in President's Personal DM
  C->>C: Record C7 receipt(p1) with handed_off_proposal_id=p2
  C->>AI: finalize-decision(p1) -> confirms "Sent request to Chandra" in Member DM
  P->>C: POST /proposals/{p2}/decisions (approve OR cancel/Decline)
  C->>AI: begin-decision(p2)
  C->>C: Single TX: C6 check (President) + C7 receipt(p2) + publish_activity
  C->>AI: finalize-decision(p2)
  AI->>MSG: Post "Done" in President DM AND "Chandra approved..." in Member DM
```

### 3.2 Clean Bundle Composition Rules (Zero Mixed DB + Network Atomicity)

Every proposal revision (`1..10` actions, same `org_id`) falls into **one** clean execution category:

| Category | Actions Allowed | Execution Pattern in Core |
| --- | --- | --- |
| **Sole Create Bundle** | `create_activity_bundle` (1 action only) | Single Core DB TX + receipt + existing post-commit hooks |
| **Sole Group Notice** | `post_group_notice` (1 action only; `1..10` target groups + optional `save_as_knowledge`) | Read-only verify → idempotent per-group Messaging send + AI knowledge sync → commit receipt with exact `delivered_groups` / `failed_groups` |
| **Sole Member Request** | `submit_president_request` (1 action only; 1 allowlisted inner action) | Read-only verify (requester + real President + dry-run inner action as President) → ensure President DM → idempotent AI `POST /v1/proposals/member-request` → commit receipt |
| **Pure Core-DB Bundle** (`1..10`) | V2 activity/session/window/volunteer actions + V3-M2 org delegation actions (`add_org_member`, `update_org_member_powers`, `update_org_member_title`, `remove_org_member`, `assign_acting_president`, `revoke_acting_president`) | **Single Core PostgreSQL TX** + `ai_approval_receipts` (atomic commit or full rollback; zero network calls inside TX!) |
| **External Group-Ops Bundle** (`1..10`) | `answer_group_escalation`, `resolve_group_conflict`, `dismiss_group_escalation`, `add_group_knowledge`, `update_group_knowledge`, `remove_group_knowledge`, `add_org_group_leader` | Read-only verify → execute idempotent Messaging / AI Engine calls outside DB TX → commit receipt with exact per-item outcome |

---

## 4. Phased Delivery Milestones

| Milestone | Repo(s) | Scope | Dependency |
| --- | --- | --- | --- |
| **V3-M2-M0** *(this milestone)* | `campusly-ai-engine` (docs only) | Freeze V3-M2 design spec, [core-command-center-v3-m2.md](../contracts/core-command-center-v3-m2.md), [engine-api.md §5.8](../contracts/engine-api.md), [V3-M2 ADR](../decisions/v3-m2-command-center.md), [V3-M2 H5 guide](../guides/frontend-v3-m2-command-center-guide.md), and roadmap | Depends on `development` @ `7011ad5` (`v3-m1-verified` at `be4b505`) |
| **V3-M2-UI** *(parallel)* | `cams-h5` | Human `org_notice` metadata parsing + `"✦ Official Notice · <Org>"` badge in `message-bubble.vue`, `<PersonalProposalCard>` renderers for all V3-M2 actions + `+ Added` / `− Removed` power diff (via hydrated `org_members`/`presets`) + partial-delivery summary + `Request from <Name>` / `Decline` UX for `member_request`, new power-aware starter chips, full mock fixtures + Android/H5 checks + screenshots | Depends only on **V3-M2-M0** |
| **V3-M2a** *(AI Engine schema, APIs & guards — deploy before or in lockstep with Core V3-M2b!)* | `campusly-ai-engine` | Migration `0005_v3_m2_command_center`, 3-layer `org_notice` double-extraction guard, `POST /v1/groups/{gid}/escalations/{id}/answer`, `POST /v1/proposals/member-request`, `origin`-aware `proposals/store.py` + dual-DM confirmations, widened `core/v2_models.py` (`extra="forbid"` synchronized), new read tools (`list_org_groups`, `list_org_escalations`, `list_group_knowledge`, `list_org_members`, `get_power_catalog`, `get_org_power_audit`), 15 new action models + deterministic power gating + prompts, real-Postgres + fake-model tests | Depends on **V3-M2-M0** |
| **V3-M2b** *(Core executor, Messaging send & tools)* | `CAMS` | Register `group_notice.send` in `POWER_CATALOG` (zero Core migration!), `MessagingEngineClient.send_message_as_human`, `_ensure_personal_dm_for_user`, new `/ai-tools/v2/*` read routes (`groups`, `members`, `power-audit`, `power-catalog`), `AIEngineClient` Leader Panel + `member-request` methods, dry-run validator + two-phase executor for all 15 new actions + post-edit notice follow-up hints, real-PostgreSQL & concurrency tests | Depends on **V3-M2-M0** (deploy after/with **V3-M2a** due to `extra="forbid"`) |
| **V3-M2c** *(Live 4-repo E2E + Chrome Walkthrough)* | All 4 repos (read-only Messaging) | Real 4-repo live E2E (`scripts/v3_m2_live_e2e.py`) + real LLM smoke + headless Chrome live walkthrough (`430×932` & `360×800`) covering multi-group notices, zero-hop escalations/conflicts/knowledge, conversational delegation, and end-to-end Member → President handoffs (publish, power grant, group leader, notice), evidence & **`v3-m2-verified`** tag | Depends on **V3-M2-UI + V3-M2a + V3-M2b** |

---

## 5. Recorded Owner Decisions (26 December 2026)

1. **V3-M2 laser scope:** Multi-group approved notices, zero-hop group knowledge/escalations/conflicts from Personal DM, conversational org delegation, and unified Member → President approval handoffs. Application Triage, Event-Day Ops, Team Mode Revival, and Poster/Blurb extraction remain in the pipeline for V3-M3 / V3-M4.
2. **Strict Messaging Engine compliance:** Notices post cleanly as the human organizer (`human:<caller>`) in a loop over target org groups where the organizer is a Messaging `manager` — zero agent-impersonation shortcuts. Missing group leader access triggers a Member → President `add_org_group_leader` request.
3. **Member → President handoffs are mandatory in V3-M2 (not optional):** All 4 allowlisted request types (`publish_activity`, `grant_org_member_powers`, `add_org_group_leader`, `post_group_notice`) route cleanly to the org's **Real `PRESIDENT`** with 1-tap Approve / Decline cards and automatic requester notifications.
4. **Org-scoped boundaries:** Notices, group escalation/knowledge actions, and member requests operate strictly on active org-bound groups (`messaging_groups.org_id == org_id`) and active org members.
5. **Zero changes to `campusly-messaging` Schema v6 (`f8-verified`)** and **zero `CAMS` database migrations**.
