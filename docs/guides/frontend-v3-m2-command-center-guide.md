# Frontend Implementation Guide: V3-M2 Personal Assistant Command Center (`cams-h5`)

**Target repository:** `cams-h5` (branch from `development` after PR #91 `01ff300`)
**Parallel development:** Designed to be built **completely in parallel** with backend **V3-M2a** (`campusly-ai-engine`) and **V3-M2b** (`CAMS`) using `cams-h5`'s existing mock seam (`src/modules/chat/data/chat.repository.ts`), then flipped to live API for **V3-M2c** 4-repo E2E.
**Frozen contracts:**
- [V3-M2 Command Center Design](../specs/2026-12-26-v3-m2-command-center-design.md)
- [Core Command Center & Member-Request Contract (`V3-M2`)](../contracts/core-command-center-v3-m2.md)
- [AI Engine HTTP API & Messaging Metadata Contract §5.8](../contracts/engine-api.md)

---

## 1. Scope & Cross-Platform Guardrails

Four clean, focused frontend updates in `cams-h5` (zero new pages required — enhances existing Chat & Personal Assistant components!):
1. **Human `org_notice` Badge (`chat.types.ts`, `chat.repository.api.ts`, `message-bubble.vue`):** Parse `metadata.kind === 'org_notice'` on **human** messages (previously dropped by `toChatMessage`) and render a subtle **"Official Notice · `<Org>`"** pill badge above `MarkdownBody` inside `message-bubble.vue` (do **not** render a separate duplicate title header — Core prefixes `**<title>**\n\n` into `message.text`, which `MarkdownBody` renders cleanly!).
2. **Rich `<PersonalProposalCard>` Renderers for All 15 V3-M2 Actions:** Structured card layouts for Multi-Group Notices (target group chips + member count total + knowledge toggle), Group Escalation/Conflict/Knowledge ops, Conversational Org Delegation (with `+ Added` / `− Removed` power diffs and high-risk amber warning for Acting President), and Member → President Handoff (`submit_president_request`). All 15 actions use `allowed_variants: ['execute']`, `preferred_variant: 'execute'`.
3. **Inbound Member Request UX (`origin === 'member_request'`):** Render a crisp **"Request from `<Name>`"** banner + request reason box on inbound President approval cards, label the cancel button **`Decline`** (still sending wire `decision: 'cancel'` — zero backend schema churn!) and terminal cancelled pill **`Declined`**, and render honest partial-delivery results (`Delivered to 3/4 groups · 1 failed`)!
4. **Expanded Power-Aware Starter Chips (`room.vue`):** Add starter chips for `group_notice.send`, `group_assistant.manage`, and org team managers (`can_manage_members`), plus full mock scenarios for headless Chrome verification. *(Post-activity-edit follow-up notice chips automatically render via the existing `reply` message `suggestions` quick-reply chips — zero new widget needed!)*

**Android `app-plus` & Cross-Platform Guardrails (`cams-h5/AGENTS.md`):**
- Zero browser-only globals (`window`, `document`, `navigator`, `new URL`, `TextEncoder`, `atob`, `replaceAll`) in shared `.ts`/`.vue` files (`npm test` runs `cross-platform-guardrails.test.mjs` and `android-compat.test.mjs`).
- Safe-area variables on all headers/bars; zero horizontal overflow at `430×932` and `360×800`.
- Before PR: run `npm run type-check && npm test && npm run test:push` and attach compressed before/after headless Chrome screenshots to the PR (never commit screenshots to git!).

---

## 2. Exact TypeScript DTO & Mapper Updates

### 2.1 Human `org_notice` Metadata (`src/modules/chat/models/chat.types.ts` & `chat.repository.api.ts`)

Add to `ChatMessage` (`src/modules/chat/models/chat.types.ts:128-145`):
```ts
export interface OrgNoticeMeta {
  orgId: number;
  orgName: string;
  title?: string;
  proposalId?: string;
}

// On ChatMessage:
orgNotice?: OrgNoticeMeta;
```

In `src/modules/chat/data/api/chat.repository.api.ts`:
- Define `parseOrgNoticeMetadata(metadata: unknown): OrgNoticeMeta | undefined` alongside `parsePersonalAssistantMetadata` (`:571`):
  - Checks `record.kind === 'org_notice'` and finite positive `orgId` and non-blank `orgName`.
  - Extracts optional trimmed `title` and `proposalId`.
- At the `toChatMessage(...)` call site (`:1861-1875`, where `parsePersonalAssistantMetadata` is called at `:1863`): when `kind === 'human'` (and not redacted), set `orgNotice: parseOrgNoticeMetadata(message.metadata)`.

In `src/modules/chat/components/message-bubble.vue` (`:5`, `MarkdownBody` at `:73`):
- When `message.orgNotice && !message.recalled`, render **only** the compact pill badge above `MarkdownBody`:
  - **`✦ Official Notice · {{ message.orgNotice.orgName }}`** (subtle teal/blue tint pill inside the bubble header).
  - Do **not** render `message.orgNotice.title` as a second header, because Core already prefixes `**<title>**\n\n` into `message.text` so `MarkdownBody` renders the title cleanly without duplication!

### 2.2 Extended Personal DM, Proposal Wire & View Models (`chat.models.ts` & `chat.types.ts`)

Extend `PersonalDmOrgResponse` / `PersonalDmOrg` (`chat.models.ts` & `chat.types.ts`):
```ts
can_manage_members?: boolean;
can_manage_acting_presidents?: boolean;
```

Extend `ProposalHydratedEntitiesResponse` (`chat.models.ts:469+`) with optional arrays (defaulting `[]` for backward compatibility; note BOTH `group_id` and `conversation_id` are distinct UUIDs!):
```ts
export interface ProposalHydratedGroupResponse {
  group_id: string;
  conversation_id: string;
  name: string;
  activity_id?: number | null;
  assistant_enabled: boolean;
  member_count: number | null;
}

export interface ProposalHydratedEscalationResponse {
  id: number;
  group_id: string;
  conversation_id: string;
  kind: 'question' | 'conflict';
  topic: string;
  summary: string;
  message_seq?: number | null;
}

export interface ProposalHydratedKnowledgeResponse {
  id: number;
  group_id: string;
  conversation_id: string;
  topic: string;
  statement: string;
}

export interface ProposalHydratedOrgMemberResponse {
  student_id: number;
  display_title?: string | null;
  is_acting_president: boolean;
  direct_powers: string[];
  effective_powers: string[];
}

export interface ProposalHydratedPowerPresetResponse {
  id: string;
  label: string;
  direct_powers: string[];
  effective_powers: string[];
}
```
*(Add optional `groups?: ProposalHydratedGroupResponse[]`, `escalations?: ProposalHydratedEscalationResponse[]`, `knowledge_items?: ProposalHydratedKnowledgeResponse[]`, `org_members?: ProposalHydratedOrgMemberResponse[]`, and `presets?: ProposalHydratedPowerPresetResponse[]` to `ProposalHydratedEntitiesResponse` so `<PersonalProposalCard>` computes exact `+ Added` / `− Removed` diffs and preset chips without extra HTTP fetches!)*

Extend `ProposalExecutionResultResponse` (`chat.models.ts:430+`) with optional fields:
```ts
export interface GroupDeliveryItemResponse {
  group_id: string;
  conversation_id: string;
  name: string;
  message_id?: string | null;
  seq?: number | null;
  knowledge_saved?: boolean | null;
  knowledge_item_id?: number | null;
  knowledge_error?: string | null;
}

export interface GroupDeliveryErrorResponse {
  group_id: string;
  conversation_id: string;
  name: string;
  error_code: string;
  error: string;
}

// Additive optional fields on ProposalExecutionResultResponse:
delivered_groups?: GroupDeliveryItemResponse[];
failed_groups?: GroupDeliveryErrorResponse[];
affected_student_ids?: number[];
closed_escalation_ids?: number[];
closed_conflict_ids?: number[];
knowledge_item_ids?: number[];
handed_off_proposal_id?: string | null;
follow_up_suggestions?: string[];
```

Extend `ProposalDetailResponse` (`chat.models.ts:475-504`) and `ProposalDetail` (`chat.types.ts`) with optional fields:
```ts
origin?: 'self' | 'member_request';
requested_by_user_id?: string | null;
requested_by_name?: string | null;
request_reason?: string | null;
```

Extend the `kind: 'proposal'` variant of the `PersonalAssistantMessage` union (`chat.types.ts:157-169`, narrowed via `ProposalPointer = Extract<PersonalAssistantMessage, { kind: 'proposal' }>` in `personal-proposal-card.vue:18`) AND update `parsePersonalAssistantMetadata` (`chat.repository.api.ts:607-627`) + mock fixtures:
- Optionally parse `origin?: 'self' | 'member_request'` and `requestedByName?: string` so the compact card placeholder immediately displays `"Request from <Name>"` even while hydrating `GET /proposals/{id}`!

---

## 3. `<PersonalProposalCard>` Renderers & UX (`personal-proposal-card.vue`)

### 3.1 Inbound Member Request Header & `Decline` Label (`origin === 'member_request'`)
- Compute `isMemberRequest = computed(() => (props.proposal?.origin ?? pointer.value?.origin) === 'member_request')`.
- **Top requester banner** (when `isMemberRequest`):
  - Pill: **`Request from {{ proposal?.requested_by_name || pointer?.requestedByName || 'Org member' }}`**
  - Quote/note block (when `proposal?.request_reason`): `"{{ proposal.request_reason }}"`
- **Button labels (`actionButtons`, `:829+`):**
  - Keep wire protocol identical: approving sends `{ decision: 'approve', variant }` (`variant: 'execute'` for all 15 V3-M2 actions), declining sends `{ decision: 'cancel' }`!
  - When `isMemberRequest`:
    - Change the ghost button label from **`Cancel`** → **`Decline`**.
    - Change the status pill when `effectiveStatus === 'cancelled'` from **`Cancelled`** → **`Declined`**.
    - Map action-specific primary approve label cleanly (e.g., `publish_activity` → **`Approve & Publish`**, `update_org_member_powers` → **`Grant Permission`**, `add_org_group_leader` → **`Add as Group Leader`**, `post_group_notice` → **`Approve & Post Notice`**, default **`Approve`**).
- **Mid-flight revocation (`missing_powers`):** Existing `hasMissingPowers` gating disables Approve automatically for BOTH operational powers (`group_notice.send`, `group_assistant.manage`) AND Core's governance sentinels (`org.manage_members`, `org.real_president`) — map those two sentinels to plain-English labels (`"Organization team management access"` / `"Real Organization President role"`).
- **Multi-card coexistence note:** `room.vue:1339-1354` (`hydrateProposalsFromMessages`) caches proposals keyed by `proposalId`, and `personal-proposal-card.vue:107-110` computes `oldRevision` strictly per `proposalId` + `revision`. Verify via unit/mock tests that multiple independent `origin === 'member_request'` cards coexist in the President's DM alongside their own `origin === 'self'` draft without ever marking each other superseded!

### 3.2 Action-Specific Previews (Replacing the Generic Fallback at `:790+`)
Add clean, compact preview renderers inside `personal-proposal-card.vue` using `hydrated_entities.groups`, `hydrated_entities.students`, `hydrated_entities.escalations`, `hydrated_entities.knowledge_items`, `hydrated_entities.org_members`, and `hydrated_entities.presets`:

- **Group lookup helper (`hydratedGroupName(id)`):** Match `g.conversation_id === id || g.group_id === id` inside `hydrated_entities.groups` so BOTH Messaging-addressed actions (`post_group_notice`, `add_org_group_leader` carrying `conversation_ids`) AND AI-Engine-addressed actions (`answer_group_escalation`, `resolve_group_conflict`, `dismiss_group_escalation`, `add/update/remove_group_knowledge` carrying `group_id`) resolve group names cleanly!

1. **`post_group_notice`:**
   - Target groups chip list: each group name (`hydratedGroupName(cid)`) + total reach line when `member_count !== null` (e.g., `3 groups · ~140 members`).
   - Notice preview box (optional bold `title` + text `text` clamped with expandable toggle if long).
   - Knowledge badge: `Save to assistant knowledge: On (Topic: <topic>)` or `Off`.
2. **Group Escalation / Conflict / Knowledge actions:**
   - `answer_group_escalation`: Group name pill (`hydratedGroupName(group_id)`) + quoted original question (`hydratedEscalationSummary`) + proposed reply text + badges (`Post in group`, `Save to knowledge`).
   - `resolve_group_conflict`: Group name pill + conflict summary + resolution mode (`Choose item #...` or `Confirm official activity info`) + optional clarification preview.
   - `dismiss_group_escalation`: Group name pill + dismissed question/conflict summary.
   - `add_group_knowledge` / `update_group_knowledge` / `remove_group_knowledge`: target group chip(s) + Topic + Statement preview (or `Remove item: <topic>`).
3. **Conversational Org Delegation actions:**
   - `add_org_member`: Student row (`Name · University ID · Dept`), optional cosmetic title pill, Preset label + expanded power chips (from `hydrated_entities.presets`, falling back to raw `preset_id` / `powers`), optional expiry in local time (`Asia/Shanghai`).
   - `update_org_member_powers`: Student row + mode badge (`Add powers` / `Replace powers` / `Revoke powers`) + crisp **`+ Added`** (green chips) / **`− Removed`** (muted red chips) power diff computed deterministically by comparing target powers (expanding `preset_id` via `hydrated_entities.presets`) against the member's baseline `direct_powers` / `effective_powers` in `hydrated_entities.org_members` (if baseline is absent in legacy/fallback payloads, display target powers directly) + optional expiry.
   - `update_org_member_title`: Student row + `Title: <new title or Cleared>`.
   - `remove_org_member`: Student row + amber notice (`Revokes org membership and all delegated powers`).
   - `assign_acting_president` / `revoke_acting_president`: Student row + **high-risk amber callout** (`Grants all current and future operational organization powers` / `Revokes temporary acting president access`).
   - `add_org_group_leader`: Student row + target group chips (`Add/promote as Messaging group leader`).
4. **`submit_president_request` (in the Member's own Personal DM):**
   - Header: **`Send request to Organization President`**
   - Renders the inner requested action cleanly (`Publish <Activity>`, `Request powers: <chips>`, `Request leader access to <Groups>`, or `Request notice broadcast to <Groups>`) + `Reason: <reason>`.
   - Primary button label: **`Send Request`** (wire `decision: 'approve', variant: 'execute'`).

### 3.3 Honest Partial-Delivery & Multi-Group Execution Results
In the `executed` result block (`personal-proposal-card.vue:1146+`):
- Render `executionResult.summary` as before.
- When `delivered_groups?.length` or `failed_groups?.length` is present:
  - Green pill/list for delivered groups (`✓ Python Workshop Group`, with subtle `· Knowledge saved` when `knowledge_saved === true`, amber `· Knowledge not saved` ONLY when `knowledge_saved === false`, and no knowledge tag when `knowledge_saved === null`, tappable via existing `open-group` event using `item.conversation_id`!).
  - Amber/red warning list when `failed_groups.length > 0` (`✕ Robotics Group — <error>`) so partial failures are 100% transparent!
- When `handed_off_proposal_id` is present (member's `submit_president_request` executed): show calm confirmation badge **`Sent to President for approval`**.

---

## 4. Power-Aware Starter Chips (`src/modules/chat/pages/room.vue:142-175`)

Extend `personalStarterChips` computation (still capped at 4 chips in empty room):
- If `hasPower('group_notice.send')`: include **`"Publish a group notice"`**.
- If `hasPower('group_assistant.manage')`: include **`"Check open group questions & conflicts"`**.
- If `canManageMembers` (from `PersonalDmOrg.can_manage_members`, covering Real President & org-owning Admin): include **`"Show my org team & powers"`**.
- Preserve existing V3-M1 priority order for Drafter (`activity.create`), Event Ops (`attendance.read_stats`, `attendance.manage`, `volunteer.manage`), and fallback chips so every persona gets tailored, immediately actionable chips!

---

## 5. Mock Mode Scenarios (`src/modules/chat/data/mock/`)

Add deterministic mock fixtures so `V3-M2-UI` is completely testable and screenshot-verifiable in headless Chrome before live backend merge:
1. **Multi-Group Notice Card (`post_group_notice`):** President drafting & approving a notice to 3 org groups (`save_as_knowledge: true`), including both a full-success receipt (`3/3 delivered`) and a partial-failure receipt (`2/3 delivered, 1 failed`), PLUS an `"Official Notice"` badged human message inside a group room (`message-bubble.vue`, verifying single title via `MarkdownBody` without duplicate header).
2. **Zero-Hop Escalation & Conflict Resolution:** Member with `group_assistant.manage` viewing unified escalations report and approving `answer_group_escalation` + `resolve_group_conflict` cards in Personal DM (with distinct `group_id` vs `conversation_id` in hydrated fixtures!).
3. **Conversational Org Delegation:** Real President approving `update_org_member_powers` (`+ Added` / `− Removed` chips) and `assign_acting_president` (amber high-risk warning).
4. **Member → President Approval Handoff (both sides!):**
   - Member side (`member_drafter`): `submit_president_request(publish_activity)` card with **`Send Request`** button → executed **`Sent to President for approval`** state.
   - President side (`president`): inbound `origin: 'member_request'` card (`Request from Rahim Ahmed`, reason box, **`Approve & Publish`** + **`Decline`** buttons, plus `Declined` terminal state) coexisting in the same DM alongside the President's own `origin: 'self'` draft without superseding it!

---

## 6. Verification Checklist (`cams-h5`)
- `npm run type-check`
- `npm test` (add unit tests covering `parseOrgNoticeMetadata`, `org_notice` badge rendering without title duplication, `hydratedGroupName` matching both `group_id` and `conversation_id`, `<PersonalProposalCard>` renderers for all 15 V3-M2 actions, `origin === 'member_request'` `Decline` / `Declined` labels & multi-card non-supersession, partial-delivery display, and extended `personalStarterChips`, plus `cross-platform-guardrails.test.mjs` and `android-compat.test.mjs`)
- `npm run test:push`
- Headless Chrome verification at `430×932` and `360×800` (zero horizontal overflow) with before/after screenshots attached to the PR (never committed to git).
