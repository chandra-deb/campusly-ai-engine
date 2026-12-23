# Frontend Implementation Guide: V2 Proposal `hydrated_entities` (Volunteers, Activities & Sessions)

**Target repository:** `Campusly-Frontend` (`cams-h5`, branch from `grp-h5-assistant`)
**Tracks:** `Campusly-Frontend#80` — *Volunteer identity hydration* (live parity + full entity hydration across Proposal Cards)
**Parallel development:** This guide freezes the exact `ProposalDetailResponse.hydrated_entities` wire contract so Frontend can complete live hydration and mock-parity alignment in parallel with the `campusly-ai-engine` and `Campusly-Core` backend PRs.
**Authoritative contracts:**
- [Core AI-Tools & Personal Assistant V2 Contract §6.2](../contracts/core-ai-tools-v2.md#62-get-apimessagingassistantproposalsproposal_id)
- [AI Engine HTTP API & Metadata v2 Contract §5.3 & §5.5](../contracts/engine-api.md#53-get-v1proposalsproposal_id)
- [Master V2 Personal Assistant Frontend Guide](frontend-v2-personal-assistant-guide.md)

---

## 1. Why `hydrated_entities` Lives at the Top Level (Not Inside `actions[]`)

In live V2 mode, every executable item in `ProposalDetailResponse.actions[]` is validated with strict `extra="forbid"` in both `Campusly-Core` and `campusly-ai-engine`, and hashed verbatim into the `C7` approval receipt `content_hash`.

Because display metadata must never enter executable action payloads:
- Canonical `assign_session_volunteers` actions contain **only** `{ type, activity_id, session_id, student_ids }`.
- Canonical `remove_session_volunteer` actions contain **only** `{ type, activity_id, session_id, student_id }`.
- Canonical `create_attendance_window` actions contain **only** `{ type, activity_id, session_id, attendance_mode, is_live, duration_minutes | opens_at + closes_at }` — they do **not** contain `activity_title` or `session_number`.

Instead, Core computes `hydrated_entities` **once at proposal validation time** (`POST /ai-tools/v2/proposals/validate`), AI Engine persists that snapshot on `ProposalRevision.hydrated_entities`, and both `GET /api/messaging/assistant/proposals/{proposal_id}` and `POST /api/messaging/assistant/proposals/{proposal_id}/decisions` return it at the top level of `ProposalDetailResponse` with **zero extra Core DB queries on read**.

---

## 2. Frozen Wire Contract (`ProposalDetailResponse.hydrated_entities`)

Both `GET /api/messaging/assistant/proposals/{proposal_id}` and `POST /api/messaging/assistant/proposals/{proposal_id}/decisions` return `hydrated_entities` with three arrays (`activities`, `sessions`, `students`):

### 2.1 Example — Bundled Attendance Window + Volunteer Assignment

```json
{
  "proposal_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
  "conversation_id": "550e8400-e29b-41d4-a716-446655440010",
  "org_id": 12,
  "org_name": "CESS",
  "revision": 1,
  "status": "pending_approval",
  "kind": "create_attendance_window",
  "title": "Set up volunteer attendance",
  "summary": "Live · 30 min · Volunteer QR · 2 volunteers",
  "cloned_from": null,
  "changes_from_previous": [],
  "allowed_variants": ["execute"],
  "preferred_variant": "execute",
  "publish_blockers": [],
  "warnings": [],
  "expires_at": "2026-12-24T09:00:00Z",
  "created_at": "2026-12-23T09:00:00Z",
  "updated_at": "2026-12-23T09:00:00Z",
  "actions": [
    {
      "type": "create_attendance_window",
      "activity_id": 101,
      "session_id": 501,
      "attendance_mode": "VOLUNTEER",
      "is_live": true,
      "duration_minutes": 30
    },
    {
      "type": "assign_session_volunteers",
      "activity_id": 101,
      "session_id": 501,
      "student_ids": [88, 92]
    }
  ],
  "hydrated_entities": {
    "activities": [
      {
        "id": 101,
        "title": "Code Sprint 2026",
        "status": "PUBLISHED"
      }
    ],
    "sessions": [
      {
        "id": 501,
        "activity_id": 101,
        "session_number": 1,
        "session_date": "2026-12-23",
        "start_time": "2026-12-23T06:00:00Z",
        "end_time": "2026-12-23T09:00:00Z",
        "location": "Engineering Hall B201"
      }
    ],
    "students": [
      {
        "student_id": 88,
        "university_id": "STU-2023-0012",
        "name": "Rahim Ahmed",
        "department": "CST",
        "year": 3
      },
      {
        "student_id": 92,
        "university_id": "STU-2023-0041",
        "name": "Sara Khan",
        "department": "CST",
        "year": 2
      }
    ]
  },
  "decision": null,
  "execution_result": null,
  "error": null
}
```

### 2.2 Example — Remove Session Volunteer

```json
{
  "actions": [
    {
      "type": "remove_session_volunteer",
      "activity_id": 101,
      "session_id": 501,
      "student_id": 88
    }
  ],
  "hydrated_entities": {
    "activities": [
      { "id": 101, "title": "Code Sprint 2026", "status": "PUBLISHED" }
    ],
    "sessions": [
      {
        "id": 501,
        "activity_id": 101,
        "session_number": 1,
        "session_date": "2026-12-23",
        "start_time": "2026-12-23T06:00:00Z",
        "end_time": "2026-12-23T09:00:00Z",
        "location": "Engineering Hall B201"
      }
    ],
    "students": [
      {
        "student_id": 88,
        "university_id": "STU-2023-0012",
        "name": "Rahim Ahmed",
        "department": "CST",
        "year": 3
      }
    ]
  }
}
```

### 2.3 Field Guarantees & Edge Cases

| Field | Guarantee | Frontend Rule |
| --- | --- | --- |
| `hydrated_entities` | Always present as `{ activities: [], sessions: [], students: [] }` on normal responses; arrays may be empty for brand-new `create_activity_bundle` proposals or on the rare Step-3 finalize fallback if AI Engine is temporarily unreachable. | Keep `hydrated_entities?: ProposalHydratedEntitiesResponse \| null` optional in TS and always fall back cleanly to `Student #<id>` / `Activity #<id>` / `Session #<id>`. |
| `hydrated_entities.students[]` | Populated from Core's `students` + `users` tables for every `assign_session_volunteers.student_ids` and `remove_session_volunteer.student_id` (including deactivated accounts on `remove_session_volunteer`). `department` is the `Department` enum string (e.g. `"CST"`, `"AI"`); `year` is a positive integer. | Index by `student_id`. Render `Name · University ID · Department` (`[name, university_id, department].filter(Boolean).join(' · ')`). |
| `hydrated_entities.activities[]` | Populated for every existing `activity_id` referenced by actions (and `cloned_from_activity_id`). | Index by `id`. Render `title` instead of `Activity #<id>`. |
| `hydrated_entities.sessions[]` | Populated for every existing `session_id` referenced by session, attendance-window, or volunteer actions. `start_time` / `end_time` are UTC ISO-8601 strings; `location` may be `null`. | Index by `id`. Render `Session <session_number>` (and local-time `Asia/Shanghai` via `chat-time.ts` if displaying session times — never raw UTC `Z`). |
| Multi-revision (`r1 → r2`) | Each `ProposalRevision` stores its own `hydrated_entities` snapshot. | Refreshing `GET /messaging/assistant/proposals/{id}` automatically replaces the cached snapshot with the latest revision's hydrated entities. |

---

## 3. Exact `cams-h5` Changes

### 3.1 TypeScript Models (`src/modules/chat/models/chat.models.ts`)

Extend `ProposalHydratedEntitiesResponse` (which currently declares only `students?`) with `activities?` and `sessions?`:

```ts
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
```

Keep `hydrated_entities?: ProposalHydratedEntitiesResponse | null;` on `ProposalDetailResponse`.

### 3.2 Proposal Card Rendering (`src/modules/chat/components/personal-assistant/personal-proposal-card.vue`)

Build three shared computed lookup maps from `detail.value?.hydrated_entities` so every section of the card resolves IDs consistently:

```ts
const hydratedActivities = computed(() => {
    const map = new Map<number, ProposalHydratedActivityResponse>();
    for (const item of detail.value?.hydrated_entities?.activities ?? []) {
        if (typeof item?.id === 'number' && item.id > 0 && !map.has(item.id)) {
            map.set(item.id, item);
        }
    }
    return map;
});

const hydratedSessions = computed(() => {
    const map = new Map<number, ProposalHydratedSessionResponse>();
    for (const item of detail.value?.hydrated_entities?.sessions ?? []) {
        if (typeof item?.id === 'number' && item.id > 0 && !map.has(item.id)) {
            map.set(item.id, item);
        }
    }
    return map;
});

const hydratedStudents = computed(() => {
    const map = new Map<number, ProposalHydratedStudentResponse>();
    for (const item of detail.value?.hydrated_entities?.students ?? []) {
        if (typeof item?.student_id === 'number' && item.student_id > 0 && !map.has(item.student_id)) {
            map.set(item.student_id, item);
        }
    }
    return map;
});
```

Then wire each action renderer cleanly:

1. **`assign_session_volunteers` (`volunteerRows`):**
   - Look up every `studentId` in `action.student_ids` via `hydratedStudents.value.get(studentId)`.
   - Format as `Name · University ID · Department`; fall back to `` `Student #${studentId}` `` if absent.
   - *(Optional cleanup)*: Once mock builders emit canonical actions + top-level `hydrated_entities` (§3.3), you can drop the non-canonical `action.volunteers` / `action.students` / `action.hydrated_students` branches so there is one unambiguous hydration path.
2. **`remove_session_volunteer` (`otherActionRows`):**
   - Replace the hardcoded `` `Student #${studentId}` `` / `` `Session #${sessionId}` `` lines:
     - Student line: look up `hydratedStudents.value.get(studentId)` → `Name · University ID · Department` (fallback `` `Student #${studentId}` ``).
     - Session/activity context line: look up `hydratedSessions.value.get(sessionId)` and `hydratedActivities.value.get(activityId)` → e.g. `` `Code Sprint 2026 · Session 1` `` (fallback `` `Session #${sessionId}` ``).
3. **`create_attendance_window` (`windowDetails`):**
   - Canonical live actions do **not** include `action.activity_title` or `action.session_number`.
   - Resolve `activityTitle` from `hydratedActivities.value.get(activityId)?.title` (fallback `` `Activity #${activityId}` ``).
   - Resolve `sessionNumber` from `hydratedSessions.value.get(sessionId)?.session_number` (fallback `` `Session #${sessionId}` `` when `sessionId !== null`).
4. **Other existing-entity actions (`otherActionRows`):**
   - `update_activity`, `publish_activity`, `add_session`, `update_session`, `delete_session`, and `extend/activate/deactivate_attendance_window` can use `hydratedActivities.value.get(activityId)?.title` and `hydratedSessions.value.get(sessionId)?.session_number` for cleaner titles (e.g. `Edit Code Sprint 2026` / `Update Session 2`) while keeping `#<id>` as fallback.

### 3.3 Align Mock Fixtures With Live Wire Shape (`src/modules/chat/data/mock/assistant-engine.ts`)

Update `buildPersonalVolunteerBundleProposal` so mock mode exercises the **exact canonical live contract** instead of embedding non-canonical fields inside `actions[]`:

- Remove `activity_title`, `session_number`, `volunteers`, and `students` from the `create_attendance_window` and `assign_session_volunteers` action objects.
- Populate top-level `hydrated_entities: { activities: [...], sessions: [...], students: [...] }` on the returned `ProposalDetailResponse`.
- Add a canonical `remove_session_volunteer` fixture/test payload using `hydrated_entities` as well.

### 3.4 Scalability Note (Client-Side Read Fan-Out From `#80`)

On the backend, `hydrated_entities` is served straight from the persisted revision snapshot (0 Core DB queries per `GET`). To keep end-to-end traffic equally scalable in `src/modules/chat/pages/room.vue`:
- Avoid passing `force = true` unconditionally in `hydrateProposalsFromMessages(...)` during `load`, `loadOlder`, and `reloadRoomMeta` when a proposal is already cached in a terminal state (`executed`, `cancelled`, `expired`, `superseded`, `failed`), so `proposalInFlight` deduplication actually protects against redundant `GET /proposals/{id}` calls on every room refresh.

---

## 4. Verification Checklist (Frontend PR)

Add/update unit tests in `src/modules/chat/tests/personal-assistant.test.mjs`:

- [ ] **Canonical `assign_session_volunteers` + `create_attendance_window` bundle:** actions contain only canonical IDs (`activity_id`, `session_id`, `student_ids`), and top-level `hydrated_entities` renders `Code Sprint 2026 · Session 1` on the window row and `Rahim Ahmed · STU-2023-0012 · CST` on the volunteer row with no duplicate rows.
- [ ] **Canonical `remove_session_volunteer`:** renders `Name · University ID · Department` and `Session <N>` from `hydrated_entities` (and falls back cleanly to `Student #<id>` / `Session #<id>` when `hydrated_entities` is absent or empty).
- [ ] **Missing/empty `hydrated_entities` resilience:** `hydrated_entities: null`, `undefined`, or `{ activities: [], sessions: [], students: [] }` renders fallback `Student #<id>` / `Activity #<id>` without throwing.
- [ ] **Mock parity:** `buildPersonalVolunteerBundleProposal` emits strictly canonical action keys (no `volunteers`, `students`, `activity_title`, `session_number` inside `actions[]`) + populated `hydrated_entities`.
- [ ] `npm run type-check`, `npm test`, and `npm run build:h5` pass cleanly.
