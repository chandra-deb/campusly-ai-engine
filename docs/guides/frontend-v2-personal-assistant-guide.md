# Frontend Implementation Guide: V2 Personal Assistant DM & Proposal Cards (`cams-h5`)

**Target repository:** `cams-h5` (branch from `development` after M4b merges)
**Parallel development:** Designed to be built **completely in parallel** with backend V2-M1 (`Campusly-Core`) and V2-M2 (`campusly-ai-engine`) using `cams-h5`'s existing `CHAT_DATA_SOURCE = 'mock'` repository seam (`src/modules/chat/data/chat.repository.ts`), then flipped to live API for V2-M3 with zero component rewrites.
**Frozen contracts:**
- [Personal Assistant V2 Design](../specs/2026-12-23-personal-assistant-v2-design.md)
- [Core AI-Tools & Personal Assistant V2 Contract](../contracts/core-ai-tools-v2.md)
- [AI Engine HTTP API & Metadata v2 Contract](../contracts/engine-api.md#5-v2-personal-assistant-dm-proposals--metadata-v2-frozen-for-v2-m0)
- [V2 Hydrated Entities Follow-Up Guide (Volunteer / Activity / Session Hydration)](frontend-v2-hydrated-entities-guide.md)

---

## 1. Scope & UX Rules

### 1.1 Eligibility & Personal Assistant DM Entry Point
- Call `openPersonalAssistantDm()` (`POST /messaging/assistant/personal-dm`) once on chat inbox bootstrap (or lazily when the logged-in user enters the Chat tab).
- **When `eligible === true`** (active `PRESIDENT`, acting `PRESIDENT`, or `ADMIN`):
  - Show a dedicated pinned **"Personal Assistant"** row at the top of `inbox.vue` (distinct agent avatar/badge, subtitle e.g. `"Create, edit & manage activities"`).
  - Tapping it opens `room.vue` for `conversation_id` (`kind === 'direct'`, `isPersonalAssistant === true`).
  - **Do NOT show** group-chat chrome (no top student activity bar, no Leader Panel tab, no `@assistant` mention picker, no DM `Draft reply` button inside the Personal Assistant DM — the organizer is talking directly to their own assistant!).
  - When empty (first open), show starter prompt chips (e.g., *"Create a workshop"*, *"Clone a past activity"*, *"Today's attendance report"*, *"Assign volunteers for today's session"*).
- **When `eligible === false`** (students, `VICE_PRESIDENT`, non-presidents, or revoked presidents) or on `503` degradation:
  - Hide the Personal Assistant entry point completely; normal chats and V1 group assistant continue unaffected.

### 1.2 Rendering Outbound Messages (`metadata` v2)
Group rooms continue using V1 `metadata` (`v: 1`, rendered by `assistant-reply.vue`). Personal Assistant DM messages from `senderKind === 'agent'` carry `metadata.v === 2` with one of three `kind` values:

1. **`kind === 'proposal'` → `<PersonalProposalCard>`:**
   - Displays the compact pointer (`headline`, `summary`) immediately as a lightweight placeholder while hydrating full live state via `getProposal(proposalId)` (`GET /messaging/assistant/proposals/{proposalId}`).
   - **Always render timestamps in local time** (using existing `chat-time.ts` / local formatting, `Asia/Shanghai`). Never show raw UTC `Z` strings.
   - **Actionable state (`status === 'pending_approval'` AND `proposal.revision === message.personalAssistant.revision`):**
     - Render structured action details:
       - For `create_activity_bundle`: title, type/category, entry mode (`Registered` / `Walk-in`), capacity/waitlist, registration window, priority badges (departments/levels), competition platform, questionnaire questions preview (`label`, `type`, `required`, `options`), reviewer emails, `create_group` badge, and ordered sessions list (date + local time + location). If `cloned_from` is present, show subtle pill: `"Based on <cloned_from.title>"`.
       - For `update_activity` / session edits: show field changes cleanly.
       - For `create_attendance_window` + `assign_session_volunteers` (single or bundled): show window mode badge (`Volunteer QR` vs `Static QR`), local time range (or `Live · N min`), and each volunteer row as **`Name · University ID · Department`** (visually verifiable!).
     - If `changes_from_previous.length > 0` (revision `>= 2`), render a highlighted **"Updated from rev `<n-1>`"** diff box listing every change.
     - If `warnings.length > 0` or `publish_blockers.length > 0`, show subtle amber callout bullets.
     - **Buttons:**
       - If `allowed_variants` contains both `"publish"` and `"draft"` (publish-ready `create_activity_bundle`): show **two approval buttons** — **`Create & Publish`** and **`Save as Draft`** (visually emphasize whichever matches `preferred_variant`), plus **`Cancel`**.
       - If `allowed_variants` is `["draft"]`: show **`Save as Draft`** + **`Cancel`** (with `publish_blockers` hint).
       - If `allowed_variants` is `["execute"]`: show **`Approve`** + **`Cancel`**.
     - Disable all buttons on the card while a decision request is in flight (`submitting`), and ignore duplicate taps.
   - **Non-actionable states (buttons hidden, status pill shown):**
     - **Older revision card** (`proposal.revision > message.personalAssistant.revision` or `status === 'superseded'`): dim card + grey pill **`Superseded by rev <n>`** (never show active Approve buttons on old revisions!).
     - **`executing`**: spinner pill **`Applying changes…`**.
     - **`executed`**: green pill **`Approved · Published`** / **`Approved · Draft saved`** / **`Done`** + `execution_result.summary` + **`Open Activity`** deep-link button when `execution_result.activity_id` is present (and **`Open Group`** when `execution_result.group_conversation_id` is present).
     - **`cancelled`**: muted pill **`Cancelled`**.
     - **`expired`**: muted pill **`Expired`** (hint: *"Ask the assistant to draft again"*).
     - **`failed`**: red pill **`Couldn't apply`** + `error.message` (e.g., stale activity conflict).
   - **Important refresh rule:** Whenever a new assistant message arrives in the DM with `kind === 'proposal'` for the same `proposalId` (new revision `r2`) or `kind === 'reply'` with `proposalId` (execution receipt), refresh the cached `ProposalDetail` for that `proposalId` so earlier cards in scrollback immediately flip to `Superseded` or `Done` without a full page reload!

2. **`kind === 'report'` → `<PersonalReportCard>`:**
   - Renders `headline`, `body`, a clean 2-column metric grid (`metrics[]`: `{ label, value }`), optional **`Open Activity`** chip if `activityId` is present, and clickable `suggestions[]` quick-reply chips (tapping sends `suggestion.message` immediately).

3. **`kind === 'reply'` → compact assistant bubble:**
   - Renders `headline`, `body`, optional **`Open Activity`** button when `activityId` is present, and clickable `suggestions[]` disambiguation / follow-up chips (e.g. `Krishna Roy · STU-2023-0012 · CST` vs `Krishna Murthi · STU-2022-0104 · AI`).

4. **Plain-text fallback:** If `metadata` is absent or unrecognized, fall back cleanly to rendering `message.text`.

---

## 2. Frozen `H5 -> Core (CAMS)` Wire Contract

All routes live under `API_CONFIG.BASE_URL` (`/api`) using the normal Campusly user session JWT and return `Cache-Control: no-store`.

### 2.1 `POST /messaging/assistant/personal-dm`
- **Request:** `{}` (empty JSON body).
- **`200 OK` (`PersonalDmResponse`):**
```json
{
  "eligible": true,
  "conversation_id": "550e8400-e29b-41d4-a716-446655440010",
  "agent_sub": "pa-u-pres-1",
  "assistant_name": "Campusly Assistant",
  "default_timezone": "Asia/Shanghai",
  "organizations": [
    { "org_id": 12, "name": "CESS", "role": "PRESIDENT", "is_acting": false }
  ]
}
```
  - Ineligible callers receive `200` with `eligible: false`, `conversation_id: null`, `organizations: []`.

### 2.2 `GET /messaging/assistant/proposals/{proposal_id}`
- **`200 OK` (`ProposalDetailResponse`):** exact schema in [Core AI-Tools V2 Contract §6.2](../contracts/core-ai-tools-v2.md#62-get-apimessagingassistantproposalsproposal_id).
- **Errors:** `403 permission_denied`, `404 proposal_not_found`, `503 assistant_unavailable`.

### 2.3 `POST /messaging/assistant/proposals/{proposal_id}/decisions`
- **Timeout:** `20s`, **no auto-retry** on timeout (idempotent server-side, user can tap again if needed).
- **Request (`ProposalDecisionRequest`, `extra="forbid"`):**
```json
{
  "revision": 2,
  "decision": "approve",
  "variant": "publish"
}
```
  - `variant`: `"publish" | "draft"` for `create_activity_bundle`, `"execute"` for all other proposals, omitted/`null` when `decision === "cancel"`.
- **`200 OK`:** updated `ProposalDetailResponse`.
- **Error mapping:**
  - `403 permission_denied` → toast `"Organizer access is no longer active"` and disable card buttons.
  - `409 proposal_superseded` → re-fetch proposal (`GET /proposals/{id}`) so card updates to `Superseded` and toast `"A newer revision is below"`.
  - `409 proposal_already_decided` / `proposal_expired` / `stale_activity` / `window_overlap` → re-fetch proposal (or apply `current_proposal` from body if present) and show the server's human-readable `message`.
  - `422 validation_failed` → show `message` inline on the card.
  - `503 assistant_unavailable` → toast `"Assistant temporarily unavailable — please try again"` (buttons remain enabled).

---

## 3. Exact `cams-h5` TypeScript Contracts

### 3.1 Wire DTOs (`src/modules/chat/models/chat.models.ts`)

Extend `MessagingPrincipalProfile.kind` from `'human'` to `'human' | 'agent'`, and add:

```ts
export interface PersonalDmOrgResponse {
    org_id: number;
    name: string;
    role: 'PRESIDENT';
    is_acting: boolean;
}

export interface PersonalDmResponse {
    eligible: boolean;
    conversation_id: string | null;
    agent_sub: string | null;
    assistant_name: string | null;
    default_timezone: string;
    organizations: PersonalDmOrgResponse[];
}

export type ProposalStatus =
    | 'pending_approval'
    | 'superseded'
    | 'executing'
    | 'executed'
    | 'cancelled'
    | 'failed'
    | 'expired';

export type ProposalVariant = 'publish' | 'draft' | 'execute';

export interface ProposalDecisionRequest {
    revision: number;
    decision: 'approve' | 'cancel';
    variant?: ProposalVariant | null;
}

export interface ProposalExecutionResultResponse {
    summary: string;
    activity_id?: number | null;
    activity_status?: string | null;
    created_session_ids: number[];
    created_window_ids: number[];
    assigned_volunteer_student_ids: number[];
    group_conversation_id?: string | null;
}

export interface ProposalErrorResponse {
    code: string;
    message: string;
}

export interface ProposalHydratedActivityResponse {
    id: number;
    title: string;
    status: string;
}

export interface ProposalHydratedSessionResponse {
    id: number;
    activity_id: number;
    session_number: number;
    session_date: string;
    start_time: string;
    end_time: string;
    location?: string | null;
}

export interface ProposalHydratedStudentResponse {
    student_id: number;
    university_id: string;
    name: string;
    department: string;
    year?: number | null;
}

export interface ProposalHydratedEntitiesResponse {
    activities?: ProposalHydratedActivityResponse[];
    sessions?: ProposalHydratedSessionResponse[];
    students?: ProposalHydratedStudentResponse[];
}

export interface ProposalDetailResponse {
    proposal_id: string;
    conversation_id: string;
    org_id: number;
    org_name: string;
    revision: number;
    status: ProposalStatus;
    kind: string;
    title: string;
    summary: string;
    cloned_from?: { activity_id: number; title: string } | null;
    changes_from_previous: string[];
    allowed_variants: ProposalVariant[];
    preferred_variant: ProposalVariant;
    publish_blockers: string[];
    warnings: string[];
    expires_at: string;
    created_at: string;
    updated_at: string;
    actions: Record<string, unknown>[];
    hydrated_entities?: ProposalHydratedEntitiesResponse | null;
    decision?: {
        decision: 'approve' | 'cancel';
        variant?: ProposalVariant | null;
        decided_at: string;
    } | null;
    execution_result?: ProposalExecutionResultResponse | null;
    error?: ProposalErrorResponse | null;
}
```

### 3.2 Domain Types & Repository Seam (`src/modules/chat/models/chat.types.ts`)

Add to `ChatConversation`:
- `isPersonalAssistant?: boolean;`

Add to `ChatMessage`:
- `personalAssistant?: PersonalAssistantMessage;`

```ts
export interface PersonalReportMetric {
    label: string;
    value: string;
}

export type PersonalAssistantMessage =
    | {
          kind: 'proposal';
          headline: string;
          body: string;
          proposalId: string;
          revision: number;
          proposalKind: string;
          summary: string;
          suggestions: AssistantSuggestion[];
      }
    | {
          kind: 'report';
          headline: string;
          body: string;
          reportType: string;
          metrics: PersonalReportMetric[];
          activityId?: number;
          suggestions: AssistantSuggestion[];
      }
    | {
          kind: 'reply';
          headline: string;
          body: string;
          activityId?: number;
          proposalId?: string;
          suggestions: AssistantSuggestion[];
      };

export interface PersonalAssistantDmInfo {
    eligible: boolean;
    conversationId: string | null;
    agentSub: string | null;
    assistantName: string | null;
    defaultTimezone: string;
    organizations: Array<{
        orgId: number;
        name: string;
        role: 'PRESIDENT';
        isActing: boolean;
    }>;
}
```

Add **3 methods** to `ChatRepository`:
```ts
openPersonalAssistantDm(): Promise<PersonalAssistantDmInfo>;
getProposal(proposalId: string): Promise<ProposalDetailResponse | null>;
decideProposal(
    proposalId: string,
    input: ProposalDecisionRequest,
): Promise<ProposalDetailResponse>;
```

---

## 4. Exact `cams-h5` File Map

1. **`src/app/core/constants/api.constants.ts`**
   - Add to `MESSAGING_ENDPOINTS`:
     - `PERSONAL_DM: '/messaging/assistant/personal-dm'`
     - `PROPOSAL_DETAIL: (id: string) => \`/messaging/assistant/proposals/${id}\``
     - `PROPOSAL_DECISIONS: (id: string) => \`/messaging/assistant/proposals/${id}/decisions\``
2. **`src/modules/chat/models/chat.models.ts`** — add wire DTOs from §3.1; widen `MessagingPrincipalProfile.kind` to `'human' | 'agent'`.
3. **`src/modules/chat/api/chat.api.ts`** — add `openPersonalAssistantDm()`, `getProposal(proposalId)`, `decideProposal(proposalId, payload)` (`timeout: 20000`, no retry).
4. **`src/modules/chat/models/chat.types.ts`** — add domain types & 3 `ChatRepository` methods from §3.2.
5. **`src/modules/chat/data/api/chat.repository.api.ts`** — implement the 3 methods + parse `metadata.v === 2` in message mapping (preserving `metadata.v === 1` untouched for group rooms).
6. **`src/modules/chat/data/mock/seed.ts`, `chat.mock.ts`, `assistant-engine.ts`** — add the 5 interactive mock scenarios in §5 below so the UI runs end-to-end with `CHAT_DATA_SOURCE = 'mock'`.
7. **`src/modules/chat/components/personal-assistant/`** (new components):
   - `personal-proposal-card.vue` — live Proposal Card (blueprint, questionnaire preview, sessions, volunteer identity rows, revision diff, two-button `Create & Publish` / `Save as Draft` or `Approve` / `Cancel`, status pills, `Open Activity` deep-link).
   - `personal-report-card.vue` — structured read-only attendance/activity report card + metric tiles + quick-reply chips.
   - `personal-reply.vue` — compact assistant reply + disambiguation `suggestions` chips + optional `Open Activity` button.
8. **`src/modules/chat/pages/inbox.vue`** — show pinned **Personal Assistant** row when `openPersonalAssistantDm().eligible === true` (and in mock mode when `viewerRole === 'president'`).
9. **`src/modules/chat/pages/room.vue`** — branch on `conversation.isPersonalAssistant`: hide group bar / DM Draft reply; render `v: 2` components; wire quick-reply chip taps to `sendMessage`; auto-refresh proposal cache when newer `proposalId` messages arrive; navigate to president activity detail on `Open Activity`.

---

## 5. Parallel Mock Mode Scenarios (`data/mock/`)

Build these 5 interactive mock flows into `src/modules/chat/data/mock/` (activated when `viewerRole === 'president'`; hidden when `viewerRole` is `'student'` or `'leader'`):

1. **Multi-turn Activity Create + Side Question + Two-Button Approve (`r1 → r2`):**
   - Prompt matching `create` + `workshop`/`activity` → creates `proposal_id: "mock-prop-create-1"` (`revision: 1`, `allowed_variants: ["publish", "draft"]`, `preferred_variant: "draft"`).
   - Follow-up side question (e.g. `"how many attended"` / `"can walk-in"`) → replies with `kind: "report"` or `kind: "reply"` **without superseding `r1`**!
   - Follow-up tweak (e.g. `"change seats to 80"` / `"add question"` / `"move to 2:30"`) → marks `r1` `superseded`, posts `revision: 2` with populated `changes_from_previous` and a sample `questionnaire_questions` entry.
   - Tapping **`Create & Publish`** or **`Save as Draft`** transitions status to `executed`, populates `execution_result` (with `activity_id`), and appends a `"Done"` `kind: "reply"` message with `"Open Activity"` deep-link.
2. **Fuzzy Clone (`"like Code Sprint ..."`):**
   - Prompt matching `like` / `clone` → posts a `create_activity_bundle` proposal with `cloned_from: { activity_id: 101, title: "Code Sprint 2025" }` and overridden fields highlighted.
3. **Attendance Report (`"attendance report"` / `"today"`):**
   - Prompt matching `attendance` + `report`/`stats`/`today` → immediately posts `kind: "report"` with 4 metric tiles (`Registered`, `Checked in`, `Active window`, `Volunteers on shift`) and follow-up chips (*"Extend window 15m"*, *"Who hasn't checked in?"*).
4. **Volunteer Disambiguation → Atomic Bundled Window + Volunteers:**
   - Prompt mentioning `"Krishna"` without ID → posts `kind: "reply"` (`headline: "Which student?"`) with two clickable chips: `"Krishna Roy · STU-2023-0012 · CST"` and `"Krishna Murthi · STU-2022-0104 · AI"`.
   - Tapping a chip (or prompting `"create attendance window ... volunteer ..."`) → posts a **bundled 2-action Proposal Card** (`[create_attendance_window(VOLUNTEER), assign_session_volunteers]`) showing each volunteer's `Name · University ID · Dept` and `Volunteer QR` badge; approving transitions to `executed`.
5. **Edge-State Fixtures (for unit tests & visual review):**
   - Seed or trigger fixtures for: `superseded` card, `cancelled` card, `expired` card, `failed` (`stale_activity` conflict), `publish_blockers` (only `Save as Draft` enabled), and `403 permission_denied`.

---

## 6. Headless Browser UI Verification & Compressed PR Screenshots

Before opening the `V2-UI` pull request, verify the finalized UI in a real **headless browser** (headless Chrome via CDP/Playwright/Puppeteer or equivalent) against `cams-h5` in mock mode (`CHAT_DATA_SOURCE = 'mock'`, mobile H5 viewport e.g. `390×844` or `430×932`) — do not rely on unit tests alone.

### 6.1 Interactive Headless Checks
Drive the real built H5 bundle (`npm run dev:h5` or `dist/build/h5`) in headless Chrome to verify:
- No console errors, uncaught promise rejections, or horizontal overflow/clipping on mobile width.
- Role switching (`president` vs `student`/`leader`) toggles the pinned Personal Assistant row cleanly.
- Tapping starter chips, quick-reply disambiguation chips, `Create & Publish`, `Save as Draft`, `Cancel`, and `Open Activity` triggers the expected visual state transitions (including `r1` immediately switching to `Superseded` when `r2` arrives).

### 6.2 Final Mock-Run Screenshots for the PR (Low-Quality / Compressed)
Once the UI is finalized, run the mock walkthrough in headless Chrome and commit screenshots under **`docs/screenshots/v2-personal-assistant-mock/`** in `cams-h5` so reviewers can inspect every state directly in the pull request:
1. `01-inbox-president.webp` (or `.jpg`/`.png`) — Inbox with pinned Personal Assistant row (plus verified hidden for `student`).
2. `02-dm-starter.webp` — Empty Personal Assistant DM with starter chips.
3. `03-proposal-create-r2-diff.webp` — Multi-turn create flow showing dimmed `Superseded` `r1`, `r2` diff box, questionnaire preview, and two-button **`Create & Publish`** / **`Save as Draft`** + **`Cancel`**.
4. `04-proposal-clone.webp` — Fuzzy clone Proposal Card (`Based on Code Sprint 2025`).
5. `05-attendance-report.webp` — Attendance report card (`kind: 'report'`) with metric tiles and follow-up chips.
6. `06-volunteer-disambiguation-bundle.webp` — Volunteer disambiguation chips and bundled **`Volunteer QR` window + volunteers (`Name · University ID · Dept`)** card.
7. `07-proposal-executed-and-edges.webp` — Approved/Executed card (`Open Activity` deep-link) plus edge states (`Cancelled` / `Expired` / `Failed` / `publish_blockers`).

**Repo-size compression requirement (mandatory):**
- **Never commit raw full-resolution/retina PNGs.**
- Downscale every screenshot to **`<= 430px` width** and convert to **low-quality compressed format** to keep GitHub repo size small:
  - Preferred: **WebP (`quality 55–65`)** or **JPEG (`quality 60–70`)**, or **quantized 8-bit PNG (`<= 128–192` colors, `optimize=True`)** matching `docs/screenshots/m4b-live/`.
  - Target **`<= 40 KB` per screenshot** (and **`<= 350 KB` total** across the whole screenshot directory).
  - Example one-liner using Python Pillow:
    ```bash
    python3 -c '
    from pathlib import Path
    from PIL import Image
    for p in Path("docs/screenshots/v2-personal-assistant-mock").glob("*.png"):
        im = Image.open(p).convert("RGB")
        if im.width > 430:
            im = im.resize((430, round(im.height * 430 / im.width)), Image.LANCZOS)
        im.save(p.with_suffix(".webp"), "WEBP", quality=60, method=6)
        p.unlink()
    '
    ```
- Use synthetic mock names/data only (no real student IDs, emails, or tokens) and embed the committed screenshots in the PR description.

---

## 7. Verification Checklist (for `V2-UI` PR)

- [ ] `npm run type-check`, `npm test`, and `npm run build:h5` pass cleanly.
- [ ] Headless Chrome (or equivalent headless browser) mock walkthrough verified with zero console errors or mobile layout overflow.
- [ ] Final mock-run screenshots compressed (`<= 430px` wide, low-quality WebP/JPEG or quantized PNG, `<= 40 KB` each), committed under `docs/screenshots/v2-personal-assistant-mock/`, and referenced in the PR description.
- [ ] Role gating: Personal Assistant DM visible for `president`, completely hidden for `student` and `leader` (and when API returns `eligible: false`).
- [ ] V1 group rooms and V1 human-to-human DM `Draft reply` are 100% unaffected (no regression on existing 585+ tests).
- [ ] Two-button `Create & Publish` vs `Save as Draft` sends exact `variant: 'publish' | 'draft'`; `Cancel` omits `variant`; buttons lock during submission.
- [ ] Superseding `r1 → r2` immediately disables `r1`'s buttons and renders `changes_from_previous` diff on `r2`.
- [ ] Side questions leave `r1` pending and actionable.
- [ ] All timestamps on Proposal Cards render in local time (`Asia/Shanghai`), never raw UTC ISO strings.
- [ ] `409 proposal_superseded` / `stale_activity` refreshes the card gracefully without crashing or leaving stale buttons active.
