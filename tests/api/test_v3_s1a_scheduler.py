"""Comprehensive V3-S1a tests: notifications API, lockstep DTOs, C7 hashing, bundles, flag & DM."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.personal_dm_run import (
    _ScopedPersonalTools,
    required_power_for_action,
)
from campusly_ai.agents.personal_models import (
    PersonalAssistantDecision,
    PersonalDmContext,
    PersonalSuggestion,
)
from campusly_ai.agents.personal_prompts import (
    PERSONAL_ASSISTANT_SYSTEM_PROMPT,
    SCHEDULER_SLICE1_PROMPT_ADDENDUM,
    build_personal_assistant_system_prompt,
)
from campusly_ai.agents.personal_validation import build_v2_reply_metadata
from campusly_ai.agents.pydantic_ai_gateway import PydanticAIGateway
from campusly_ai.api.app import create_app
from campusly_ai.auth.ai_tokens import sign_ai_token
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.client import CoreClient, CoreContractError, CorePermissionDenied
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.v2_models import (
    ActivityUpdatePatch,
    AfterScheduleTrigger,
    AssignSessionVolunteersAction,
    AtTimeTrigger,
    CancelScheduledActionAction,
    CreateAttendanceWindowAction,
    HydratedActivity,
    HydratedEntities,
    HydratedScheduledActionOut,
    OrganizerActivityDetail,
    OrganizerContext,
    OrganizerOrgContext,
    OrganizerSession,
    ProposalExecutionResultOut,
    PublishActivityAction,
    PublishActivityRequestPayload,
    RelativeToEventTrigger,
    RemoveGroupKnowledgeAction,
    RescheduleScheduledActionAction,
    ResumeScheduledActionAction,
    SchedulablePostGroupNoticeAction,
    SchedulablePostNoticeRequestPayload,
    ScheduleActionAction,
    ScheduleActionRequestPayload,
    ScheduledActionDetailOut,
    ScheduledActionEventOut,
    SessionSpec,
    StudentSearchItem,
    SubmitPresidentRequestAction,
    UpdateActivityAction,
    UpdateGroupKnowledgeAction,
    canonicalize_v2_actions,
    compute_proposal_content_hash,
    serialize_v2_action,
)
from campusly_ai.db.models import PersonalDm, Proposal, Run
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import claim_next, enqueue_personal_dm_turn
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.messaging.models import ChatMessage, validate_metadata
from campusly_ai.proposals.diff import build_proposal_presentation, compute_changes_from_previous
from campusly_ai.proposals.store import cancel_active_proposal, create_or_revise_proposal
from campusly_ai.settings import Settings
from campusly_ai.worker import _execute_one, tick
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway
from tests.keys import KeyPair, generate_keypair

# Sunday 2026-12-27 16:00 Asia/Shanghai == 2026-12-27 08:00:00Z
T0 = datetime(2026, 12, 27, 8, 0, 0, tzinfo=UTC)
MON_10AM_CST = datetime(2026, 12, 28, 2, 0, 0, tzinfo=UTC)  # Mon 28 Dec, 10:00 Asia/Shanghai
TUE_10AM_CST = datetime(2026, 12, 29, 2, 0, 0, tzinfo=UTC)  # Tue 29 Dec, 10:00 Asia/Shanghai
WED_14PM_CST = datetime(2026, 12, 30, 6, 0, 0, tzinfo=UTC)  # Wed 30 Dec, 14:00 Asia/Shanghai
FACTS_V1 = "facts-0123456789abcdef"


def _auth_header(
    core_pair: KeyPair,
    *,
    scope: str,
    actor_id: str | None = "u-pres-1",
    now: datetime = T0,
) -> dict[str, str]:
    payload: dict[str, object] = {
        "iss": "campusly-core",
        "aud": CORE_TO_AI_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=120)).timestamp()),
        "scope": scope,
    }
    if actor_id is not None:
        payload["actor_id"] = actor_id
    token = jwt.encode(
        payload,
        key=core_pair.private_key,
        algorithm="EdDSA",
        headers={"kid": core_pair.kid},
    )
    return {"Authorization": f"Bearer {token}"}


def _make_deps(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core: FakeCore,
    messaging: FakeMessaging,
    gateway: FakeGateway,
    *,
    now: list[datetime],
) -> Deps:
    core_client = CoreClient(
        httpx.AsyncClient(transport=core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    return Deps(
        settings=settings,
        session_factory=session_factory,
        core=core_client,
        tokens=AgentTokenCache(core_client.agent_credential),
        http=httpx.AsyncClient(transport=messaging.transport),
        gateway=gateway,
        clock=lambda: now[0],
    )


def _sample_activity_detail(
    *,
    activity_id: int = 42,
    org_id: int = 12,
    status: str = "DRAFT",
    facts_version: str | None = FACTS_V1,
) -> OrganizerActivityDetail:
    return OrganizerActivityDetail(
        id=activity_id,
        org_id=org_id,
        org_name="CESS",
        title="Code Sprint 2026",
        description="Annual campus coding sprint",
        category="Technology",
        type="COMPETITION",
        status=status,
        entry_mode="REGISTERED",
        registration_mode="INDIVIDUAL",
        max_participants=80,
        has_waitlist=True,
        waitlist_max=20,
        registration_open=datetime(2026, 12, 28, 1, 0, 0, tzinfo=UTC),
        registration_close=datetime(2026, 12, 29, 15, 59, 0, tzinfo=UTC),
        start_date=WED_14PM_CST,
        end_date=datetime(2026, 12, 30, 9, 0, 0, tzinfo=UTC),
        requires_approval=False,
        updated_at=T0,
        registered_count=12,
        waitlist_count=0,
        pending_approval_count=0,
        version="act-1122334455667788",
        facts_version=facts_version,
        sessions=[
            OrganizerSession(
                id=501,
                session_number=1,
                session_date=date(2026, 12, 30),
                start_time=WED_14PM_CST,
                end_time=datetime(2026, 12, 30, 9, 0, 0, tzinfo=UTC),
                location="Hall B201",
                status="SCHEDULED",
                window_count=0,
                volunteer_count=0,
            )
        ],
    )


def _sample_scheduled_action(
    *,
    sched_id: str | None = None,
    org_id: int = 12,
    action_type: str = "post_group_notice",
    status: str = "paused_stale",
    edit_rev: int = 3,
    pause_reason: str | None = "activity_facts_changed",
    depends_on_schedule_id: str | None = None,
    run_at: datetime | None = TUE_10AM_CST,
) -> ScheduledActionDetailOut:
    sid = sched_id or str(uuid4())
    return ScheduledActionDetailOut(
        id=sid,
        org_id=org_id,
        org_name="CESS",
        title="Code Sprint 24h reminder",
        edit_rev=edit_rev,
        action_type=action_type,
        action_payload={
            "type": action_type,
            "conversation_ids": [str(uuid4())],
            "text": "Reminder: Code Sprint starts tomorrow in Hall B201.",
            "linked_activity_id": 42,
            "expected_facts_version": FACTS_V1,
        }
        if action_type == "post_group_notice"
        else {
            "type": action_type,
            "activity_id": 42,
            "expected_version": "act-1122334455667788",
            "create_group": True,
        },
        trigger_type="relative_to_event" if depends_on_schedule_id is None else "after_schedule",
        run_at=run_at,
        run_at_local_label="Tue 29 Dec, 10:00" if run_at else None,
        display_timezone="Asia/Shanghai",
        linked_activity_id=42,
        linked_activity_title="Code Sprint 2026",
        linked_session_id=501,
        relative_anchor="session_start" if depends_on_schedule_id is None else None,
        offset_minutes=-1440 if depends_on_schedule_id is None else None,
        depends_on_schedule_id=depends_on_schedule_id,
        depends_on_title="Publish Code Sprint" if depends_on_schedule_id else None,
        delay_minutes=0,
        stale_policy="pause_on_change",
        status=status,  # type: ignore[arg-type]
        pause_reason=pause_reason,
        attempts=0,
        max_attempts=4,
        created_at=T0,
        events=[
            ScheduledActionEventOut(
                id=str(uuid4()),
                event_type="paused_stale",
                edit_rev=edit_rev,
                from_status="pending",
                to_status="paused_stale",
                detail={"pause_reason": pause_reason},
                created_at=T0,
            )
        ],
    )


# ------------------------------------------------------------------
# A. POST /v1/personal-dms/{user_id}/notifications, Queue, Worker, Metadata
# ------------------------------------------------------------------


async def test_personal_dm_notifications_endpoint_resync_exemption_and_worker_delivery(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    """Verify notifications API (202/200/404/409/422/auth), resync exemption, and DM delivery."""
    core_pair, _ = core_keypair
    clock_now = [T0]
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    transport = ASGITransport(app=app)

    owner_conv = uuid4()
    other_conv = uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    PersonalDm(
                        user_id="u-pres-1",
                        conversation_id=owner_conv,
                        agent_sub="pa-u-pres-1",
                        needs_resync=True,  # Must NOT block personal_dm_notification!
                    ),
                    PersonalDm(
                        user_id="u-other-1",
                        conversation_id=other_conv,
                        agent_sub="pa-u-other-1",
                    ),
                ]
            )
            # Also enqueue a personal_dm_turn that MUST stay blocked while needs_resync=True
            await enqueue_personal_dm_turn(
                session,
                "u-pres-1",
                ChatMessage(
                    id=uuid4(),
                    seq=1,
                    sender="human:u-pres-1",
                    text="Hello while resyncing",
                    created_at=T0,
                ),
                now=T0,
                coalesce_seconds=0.0,
            )

    notify_hdr = _auth_header(core_pair, scope="personal_dms:notify", actor_id=None)
    wrong_scope_hdr = _auth_header(core_pair, scope="personal_dms:write", actor_id="u-pres-1")
    sched_uuid = str(uuid4())
    idem_key = f"sae-{uuid4()}"

    valid_payload: dict[str, Any] = {
        "idempotency_key": idem_key,
        "headline": "  Scheduled reminder paused  ",
        "body": "  Venue changed to C305. Your reminder shifted to Tue 10:00 and paused.  ",
        "severity": "warning",
        "scheduled_action_id": sched_uuid,
        "activity_id": 42,
        "suggestions": [
            {
                "label": "Review & resume reminder",
                "message": f"Review and resume scheduled action {sched_uuid}",
            },
            {
                "label": "Cancel reminder",
                "message": f"Cancel scheduled action {sched_uuid}",
            },
        ],
    }

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        # 1. Auth checks: 401 missing auth, 403 wrong scope
        r_no_auth = await client.post("/v1/personal-dms/u-pres-1/notifications", json=valid_payload)
        assert r_no_auth.status_code == 401
        assert r_no_auth.headers.get("cache-control") == "no-store"

        r_wrong_scope = await client.post(
            "/v1/personal-dms/u-pres-1/notifications",
            headers=wrong_scope_hdr,
            json=valid_payload,
        )
        assert r_wrong_scope.status_code == 403
        assert r_wrong_scope.headers.get("cache-control") == "no-store"

        # 2. 404 when PersonalDm does not exist
        r_missing = await client.post(
            "/v1/personal-dms/u-unknown/notifications",
            headers=notify_hdr,
            json=valid_payload,
        )
        assert r_missing.status_code == 404
        assert r_missing.json() == {"error": "personal_dm_not_found"}
        assert r_missing.headers.get("cache-control") == "no-store"

        # 3. 422 validation checks (extra="forbid", colon in key, bad severity, >4 chips, bool aid)
        bad_payloads: list[dict[str, Any]] = [
            {**valid_payload, "idempotency_key": "bad:colon"},
            {**valid_payload, "headline": "   "},
            {**valid_payload, "body": "   "},
            {**valid_payload, "severity": "critical"},
            {**valid_payload, "scheduled_action_id": "not-a-uuid"},
            {**valid_payload, "activity_id": 0},
            {**valid_payload, "activity_id": True},
            {**valid_payload, "extra_field": "forbidden"},
            {
                **valid_payload,
                "suggestions": [{"label": "ok", "message": "ok", "extra": 1}],
            },
            {
                **valid_payload,
                "suggestions": [{"label": f"L{i}", "message": f"M{i}"} for i in range(5)],
            },
        ]
        for bad in bad_payloads:
            r_bad = await client.post(
                "/v1/personal-dms/u-pres-1/notifications",
                headers=notify_hdr,
                json=bad,
            )
            assert r_bad.status_code == 422, f"Expected 422 for {bad!r}, got {r_bad.status_code}"

        # 4. 202 Accepted on fresh enqueue
        r_fresh = await client.post(
            "/v1/personal-dms/u-pres-1/notifications",
            headers=notify_hdr,
            json=valid_payload,
        )
        assert r_fresh.status_code == 202, r_fresh.text
        assert r_fresh.headers.get("cache-control") == "no-store"
        assert r_fresh.json() == {"status": "queued", "idempotency_key": idem_key}

        # 5. 200 OK on idempotent replay (zero duplicate rows)
        r_replay = await client.post(
            "/v1/personal-dms/u-pres-1/notifications",
            headers=notify_hdr,
            json=valid_payload,
        )
        assert r_replay.status_code == 200
        assert r_replay.json() == {"status": "queued", "idempotency_key": idem_key}

        # 6. 409 idempotency_conflict if same key reused for another user
        r_conflict = await client.post(
            "/v1/personal-dms/u-other-1/notifications",
            headers=notify_hdr,
            json=valid_payload,
        )
        assert r_conflict.status_code == 409
        assert r_conflict.json() == {"error": "idempotency_conflict"}

        # 7. Enqueue informational requester notification (no scheduled_action_id, empty chips)
        info_key = f"sae-info-{uuid4()}"
        r_info = await client.post(
            "/v1/personal-dms/u-other-1/notifications",
            headers=notify_hdr,
            json={
                "idempotency_key": info_key,
                "headline": "Scheduled action completed",
                "body": "The scheduled publish you requested succeeded.",
                "severity": "success",
                "activity_id": 42,
            },
        )
        assert r_info.status_code == 202

    # 8. Verify resync exemption on claim_next: personal_dm_notification IS claimed while
    #    personal_dm_turn stays held behind needs_resync=True!
    async with session_factory() as session:
        runs = (
            (
                await session.execute(
                    select(Run).where(Run.kind == "personal_dm_notification").order_by(Run.id.asc())
                )
            )
            .scalars()
            .all()
        )
        assert len(runs) == 2
        assert runs[0].dedupe_key == f"dm_notify:{idem_key}"
        assert runs[0].sender == "core"
        assert runs[0].group_id is None
        assert runs[0].personal_dm_user_id == "u-pres-1"

    # Run worker _execute_one directly while needs_resync=True remains active:
    # both personal_dm_notification runs deliver cleanly while personal_dm_turn stays blocked!
    core = FakeCore(now=T0)
    messaging = FakeMessaging(now=T0)
    messaging.add_group(owner_conv, ["human:u-pres-1", "agent:pa-u-pres-1"], kind="direct")
    messaging.add_group(other_conv, ["human:u-other-1", "agent:pa-u-other-1"], kind="direct")
    gateway = FakeGateway()
    deps = _make_deps(settings, session_factory, core, messaging, gateway, now=clock_now)

    executed = 0
    while await _execute_one(deps, now=T0):
        executed += 1
    assert executed == 2

    # Verify owner notification message & metadata v2
    owner_msgs = messaging._rooms[owner_conv].messages
    assert len(owner_msgs) == 1
    owner_msg = owner_msgs[0]
    expected_ck = f"sntf-{hashlib.sha256(idem_key.encode('utf-8')).hexdigest()[:24]}"
    assert ("agent:pa-u-pres-1", expected_ck) in messaging._rooms[owner_conv].send_keys
    assert re.fullmatch(r"^[A-Za-z0-9._-]{1,128}$", expected_ck)
    assert ":" not in expected_ck
    assert owner_msg.metadata is not None
    validate_metadata(owner_msg.metadata)
    assert owner_msg.metadata["v"] == 2
    assert owner_msg.metadata["kind"] == "reply"
    assert owner_msg.metadata["headline"] == "Scheduled reminder paused"
    assert owner_msg.metadata["scheduledActionId"] == sched_uuid
    assert owner_msg.metadata["activityId"] == 42
    assert owner_msg.metadata["suggestions"] == [
        {
            "label": "Review & resume reminder",
            "message": f"Review and resume scheduled action {sched_uuid}",
        },
        {
            "label": "Cancel reminder",
            "message": f"Cancel scheduled action {sched_uuid}",
        },
    ]

    # Verify informational requester notification OMITS scheduledActionId!
    other_msgs = messaging._rooms[other_conv].messages
    assert len(other_msgs) == 1
    other_meta = other_msgs[0].metadata
    assert other_meta is not None
    assert "scheduledActionId" not in other_meta
    assert other_meta["suggestions"] == []

    # Verify personal_dm_turn is STILL pending because needs_resync=True
    lease_blocked = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease_blocked is None


def test_build_v2_reply_metadata_scheduled_action_id_omission_and_budget() -> None:
    """Omitting scheduled_action_id stays byte-identical; setting it preserves budget <= 4096 B."""
    base = build_v2_reply_metadata(headline="Done", body="Saved.", activity_id=10)
    assert "scheduledActionId" not in base
    assert set(base.keys()) == {
        "v",
        "kind",
        "headline",
        "body",
        "activityId",
        "proposalId",
        "suggestions",
    }

    sid = str(uuid4())
    heavy = build_v2_reply_metadata(
        headline="H" * 120,
        body="B" * 2000,
        activity_id=42,
        scheduled_action_id=sid,
        suggestions=[
            PersonalSuggestion(label=f"Chip {i} " + "L" * 70, message=f"Msg {i} " + "M" * 220)
            for i in range(4)
        ],
    )
    validate_metadata(heavy)
    assert heavy["scheduledActionId"] == sid


# ------------------------------------------------------------------
# B. Recursive exclude_unset=True C7 Serialization Parity
# ------------------------------------------------------------------


def test_recursive_exclude_unset_c7_serialization_parity_and_idempotence() -> None:
    """Nested patch / knowledge / management / member-request preserve exact C7 hashes."""
    gid = str(uuid4())
    sid = str(uuid4())
    cid = str(uuid4())
    pid = uuid4()

    # 1. ScheduleActionAction wrapping UpdateActivityAction.patch
    sched_upd = ScheduleActionAction(
        type="schedule_action",
        title="Raise capacity Monday",
        trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        action=UpdateActivityAction(
            type="update_activity",
            activity_id=42,
            expected_version="act-1122334455667788",
            patch=ActivityUpdatePatch(max_participants=100),
        ),
    )
    ser_upd = serialize_v2_action(sched_upd)
    assert ser_upd["stale_policy"] == "pause_on_change"
    assert ser_upd["action"] == {
        "type": "update_activity",
        "activity_id": 42,
        "expected_version": "act-1122334455667788",
        "patch": {"max_participants": 100},
    }
    _, re_ser_upd = canonicalize_v2_actions([ser_upd])
    assert re_ser_upd == [ser_upd]
    h1 = compute_proposal_content_hash(
        proposal_id=pid, revision=1, org_id=12, variant="execute", actions=[ser_upd]
    )
    h2 = compute_proposal_content_hash(
        proposal_id=pid, revision=1, org_id=12, variant="execute", actions=re_ser_upd
    )
    assert h1 == h2

    # 2. ScheduleActionAction wrapping UpdateGroupKnowledgeAction (explicit activity_id=None kept)
    sched_kb = ScheduleActionAction(
        type="schedule_action",
        title="Unlink FAQ item",
        trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        action=UpdateGroupKnowledgeAction.model_validate(
            {
                "type": "update_group_knowledge",
                "group_id": gid,
                "item_id": 7,
                "activity_id": None,
            }
        ),
    )
    ser_kb = serialize_v2_action(sched_kb)
    assert ser_kb["action"] == {
        "type": "update_group_knowledge",
        "group_id": gid,
        "item_id": 7,
        "activity_id": None,
    }
    assert "topic" not in ser_kb["action"]
    assert canonicalize_v2_actions([ser_kb])[1] == [ser_kb]

    # 3. RescheduleScheduledActionAction: explicit updated_notice_title=None kept, unset omitted
    resched_clear_title = RescheduleScheduledActionAction.model_validate(
        {
            "type": "reschedule_scheduled_action",
            "scheduled_action_id": sid,
            "expected_edit_rev": 2,
            "updated_notice_title": None,
        }
    )
    ser_resched = serialize_v2_action(resched_clear_title)
    assert ser_resched == {
        "type": "reschedule_scheduled_action",
        "scheduled_action_id": sid,
        "expected_edit_rev": 2,
        "updated_notice_title": None,
    }
    assert canonicalize_v2_actions([ser_resched])[1] == [ser_resched]

    # 4. ResumeScheduledActionAction: zero optional fields omits all optional keys
    resume_bare = ResumeScheduledActionAction(
        type="resume_scheduled_action",
        scheduled_action_id=sid,
        expected_edit_rev=3,
    )
    ser_resume = serialize_v2_action(resume_bare)
    assert ser_resume == {
        "type": "resume_scheduled_action",
        "scheduled_action_id": sid,
        "expected_edit_rev": 3,
    }
    assert canonicalize_v2_actions([ser_resume])[1] == [ser_resume]

    # 5. SubmitPresidentRequestAction wrapping ScheduleActionRequestPayload
    mem_req = SubmitPresidentRequestAction(
        type="submit_president_request",
        reason="Please schedule official notice",
        requested_action=ScheduleActionRequestPayload(
            type="schedule_action",
            title="Schedule reminder",
            trigger=RelativeToEventTrigger(
                type="relative_to_event",
                activity_id=42,
                anchor="activity_start",
                offset_minutes=-1440,
                expected_resolved_run_at=TUE_10AM_CST,
            ),
            action=SchedulablePostNoticeRequestPayload(
                type="post_group_notice",
                conversation_ids=[cid],
                text="Starts tomorrow!",
                linked_activity_id=42,
                expected_facts_version=FACTS_V1,
            ),
        ),
    )
    ser_req = serialize_v2_action(mem_req)
    assert "session_id" not in ser_req["requested_action"]["trigger"]
    assert "knowledge_topic" not in ser_req["requested_action"]["action"]
    assert canonicalize_v2_actions([ser_req])[1] == [ser_req]


# ------------------------------------------------------------------
# C. Allowlist (14 vs 13), Triggers, & All Bundle Composition Rules
# ------------------------------------------------------------------


def test_schedulable_allowlist_14_allowed_and_13_excluded() -> None:
    """All 14 operational actions validate inside schedule_action; all 13 excluded fail closed."""
    cid = str(uuid4())
    gid = str(uuid4())
    sample_session = SessionSpec(
        session_date=date(2026, 12, 30),
        start_time=WED_14PM_CST,
        end_time=datetime(2026, 12, 30, 9, 0, 0, tzinfo=UTC),
        location="B201",
    )
    allowed_14: list[dict[str, Any]] = [
        {"type": "post_group_notice", "conversation_ids": [cid], "text": "Hello"},
        {"type": "publish_activity", "activity_id": 42, "expected_version": "act-1"},
        {
            "type": "update_activity",
            "activity_id": 42,
            "expected_version": "act-1",
            "patch": {"max_participants": 90},
        },
        {
            "type": "add_session",
            "activity_id": 42,
            "expected_version": "act-1",
            "session": sample_session.model_dump(mode="json"),
        },
        {
            "type": "update_session",
            "activity_id": 42,
            "session_id": 501,
            "expected_version": "act-1",
            "session": sample_session.model_dump(mode="json"),
        },
        {
            "type": "create_attendance_window",
            "activity_id": 42,
            "session_id": 501,
            "attendance_mode": "VOLUNTEER",
            "is_live": True,
            "duration_minutes": 15,
        },
        {
            "type": "extend_attendance_window",
            "activity_id": 42,
            "window_id": 701,
            "additional_minutes": 10,
        },
        {"type": "activate_attendance_window", "activity_id": 42, "window_id": 701},
        {"type": "deactivate_attendance_window", "activity_id": 42, "window_id": 701},
        {
            "type": "assign_session_volunteers",
            "activity_id": 42,
            "session_id": 501,
            "student_ids": [88],
        },
        {
            "type": "remove_session_volunteer",
            "activity_id": 42,
            "session_id": 501,
            "student_id": 88,
        },
        {
            "type": "add_group_knowledge",
            "group_ids": [gid],
            "topic": "Passcode",
            "statement": "Room code is 1234",
        },
        {
            "type": "update_group_knowledge",
            "group_id": gid,
            "item_id": 10,
            "statement": "Room code is 5678",
        },
        {"type": "remove_group_knowledge", "group_id": gid, "item_id": 10},
    ]
    assert len(allowed_14) == 14
    for inner in allowed_14:
        typed, _ = canonicalize_v2_actions(
            [
                {
                    "type": "schedule_action",
                    "title": f"Run {inner['type']}",
                    "trigger": {"type": "at_time", "run_at": MON_10AM_CST.isoformat()},
                    "action": inner,
                }
            ]
        )
        assert len(typed) == 1

    excluded_13: list[dict[str, Any]] = [
        {"type": "create_activity_bundle", "title": "New", "activity_type": "WORKSHOP"},
        {"type": "delete_session", "activity_id": 42, "session_id": 501, "expected_version": "v1"},
        {
            "type": "answer_group_escalation",
            "group_id": gid,
            "escalation_id": 1,
            "reply_text": "Hi",
        },
        {
            "type": "resolve_group_conflict",
            "group_id": gid,
            "conflict_id": 1,
            "resolution_action": "confirm_core",
        },
        {"type": "dismiss_group_escalation", "group_id": gid, "escalation_id": 1},
        {"type": "add_org_member", "student_id": 88},
        {"type": "update_org_member_powers", "student_id": 88, "mode": "replace", "powers": []},
        {"type": "update_org_member_title", "student_id": 88, "display_title": "Lead"},
        {"type": "remove_org_member", "student_id": 88},
        {"type": "assign_acting_president", "student_id": 88},
        {"type": "revoke_acting_president", "student_id": 88},
        {"type": "add_org_group_leader", "student_id": 88, "conversation_ids": [cid]},
        {
            "type": "submit_president_request",
            "reason": "Pls",
            "requested_action": {
                "type": "publish_activity",
                "activity_id": 42,
                "expected_version": "act-1",
            },
        },
    ]
    assert len(excluded_13) == 13
    for inner in excluded_13:
        with pytest.raises(ValidationError):
            canonicalize_v2_actions(
                [
                    {
                        "type": "schedule_action",
                        "title": f"Bad {inner['type']}",
                        "trigger": {"type": "at_time", "run_at": MON_10AM_CST.isoformat()},
                        "action": inner,
                    }
                ]
            )


def test_schedule_triggers_and_bundle_composition_rules() -> None:
    """Verify chaining, stale_policy, target caps, versioned mutation caps, and conflict guards."""
    cid1 = str(uuid4())
    cid2 = str(uuid4())

    # 1. Valid chained publish(create_group=True) -> notice(include_parent_created_group=True)
    pub_step = ScheduleActionAction(
        type="schedule_action",
        step_ref="publish_step",
        title="Publish Code Sprint",
        trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        action=PublishActivityAction(
            type="publish_activity",
            activity_id=42,
            expected_version="act-1122334455667788",
            create_group=True,
        ),
    )
    notice_step = ScheduleActionAction(
        type="schedule_action",
        step_ref="announce_step",
        title="Announce Code Sprint",
        trigger=AfterScheduleTrigger(type="after_schedule", depends_on_ref="publish_step"),
        action=SchedulablePostGroupNoticeAction(
            type="post_group_notice",
            conversation_ids=[cid1],
            text="Code Sprint is now open!",
            linked_activity_id=42,
            expected_facts_version=FACTS_V1,
            include_parent_created_group=True,
        ),
    )
    typed, canonical = canonicalize_v2_actions([pub_step, notice_step])
    assert len(typed) == 2
    assert canonical[0]["stale_policy"] == "pause_on_change"
    assert canonical[1]["stale_policy"] == "pause_on_change"

    # Also valid: conversation_ids=[] when include_parent_created_group=True!
    only_new_group = ScheduleActionAction(
        type="schedule_action",
        title="Welcome new group",
        trigger=AfterScheduleTrigger(type="after_schedule", depends_on_ref="publish_step"),
        action=SchedulablePostGroupNoticeAction(
            type="post_group_notice",
            conversation_ids=[],
            text="Welcome to the activity group!",
            linked_activity_id=42,
            expected_facts_version=FACTS_V1,
            include_parent_created_group=True,
        ),
    )
    assert len(canonicalize_v2_actions([pub_step, only_new_group])[0]) == 2

    # 2. Depth-2 chain rejected (chain_depth_exceeded)
    depth2 = ScheduleActionAction(
        type="schedule_action",
        title="Chain off child",
        trigger=AfterScheduleTrigger(type="after_schedule", depends_on_ref="announce_step"),
        action=SchedulablePostGroupNoticeAction(
            type="post_group_notice",
            conversation_ids=[cid2],
            text="Too deep",
        ),
    )
    with pytest.raises(ValueError, match="chain_depth_exceeded"):
        canonicalize_v2_actions([pub_step, notice_step, depth2])

    # 3. Forward/unknown depends_on_ref rejected
    with pytest.raises(ValueError, match="invalid_depends_on_ref"):
        canonicalize_v2_actions([notice_step, pub_step])

    # 4. >5 children per parent rejected
    six_children = [
        ScheduleActionAction(
            type="schedule_action",
            title=f"Child {i}",
            trigger=AfterScheduleTrigger(type="after_schedule", depends_on_ref="publish_step"),
            action=SchedulablePostGroupNoticeAction(
                type="post_group_notice",
                conversation_ids=[cid1],
                text=f"Notice {i}",
            ),
        )
        for i in range(6)
    ]
    with pytest.raises(ValueError, match="chain_children_limit_exceeded"):
        canonicalize_v2_actions([pub_step, *six_children])

    # 5. >1 versioned Core mutation per activity_id rejected
    upd_same_act = ScheduleActionAction(
        type="schedule_action",
        title="Second versioned edit",
        trigger=AtTimeTrigger(type="at_time", run_at=TUE_10AM_CST),
        action=UpdateActivityAction(
            type="update_activity",
            activity_id=42,
            expected_version="act-1122334455667788",
            patch=ActivityUpdatePatch(max_participants=90),
        ),
    )
    with pytest.raises(ValueError, match="duplicate_activity_mutation_in_bundle"):
        canonicalize_v2_actions([pub_step, upd_same_act])

    # 6. Activity-linked notice chained after fact-mutating parent on same activity rejected!
    fact_parent = ScheduleActionAction(
        type="schedule_action",
        step_ref="edit_step",
        title="Edit activity",
        trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        action=UpdateActivityAction(
            type="update_activity",
            activity_id=42,
            expected_version="act-1122334455667788",
            patch=ActivityUpdatePatch(title="Renamed Code Sprint"),
        ),
    )
    linked_after_edit = ScheduleActionAction(
        type="schedule_action",
        title="Stale notice",
        trigger=AfterScheduleTrigger(type="after_schedule", depends_on_ref="edit_step"),
        action=SchedulablePostGroupNoticeAction(
            type="post_group_notice",
            conversation_ids=[cid1],
            text="Check the venue!",
            linked_activity_id=42,
            expected_facts_version=FACTS_V1,
        ),
    )
    with pytest.raises(ValueError, match="cannot_chain_notice_after_fact_mutation"):
        canonicalize_v2_actions([fact_parent, linked_after_edit])

    # 7. Distinct Messaging target cap (>10) rejected across bundle
    cids_6 = [str(uuid4()) for _ in range(6)]
    cids_5 = [str(uuid4()) for _ in range(5)]
    n1 = ScheduleActionAction(
        type="schedule_action",
        title="Batch 1",
        trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        action=SchedulablePostGroupNoticeAction(
            type="post_group_notice", conversation_ids=cids_6, text="Hi 1"
        ),
    )
    n2 = ScheduleActionAction(
        type="schedule_action",
        title="Batch 2",
        trigger=AtTimeTrigger(type="at_time", run_at=TUE_10AM_CST),
        action=SchedulablePostGroupNoticeAction(
            type="post_group_notice", conversation_ids=cids_5, text="Hi 2"
        ),
    )
    with pytest.raises(ValueError, match="bundle_target_limit_exceeded"):
        canonicalize_v2_actions([n1, n2])

    # 8. Fixed attendance window disallowed under relative_to_event
    with pytest.raises(ValidationError, match="fixed_window_relative_unsupported"):
        ScheduleActionAction(
            type="schedule_action",
            title="Bad fixed window",
            trigger=RelativeToEventTrigger(
                type="relative_to_event",
                activity_id=42,
                session_id=501,
                anchor="session_start",
                offset_minutes=10,
                expected_resolved_run_at=WED_14PM_CST + timedelta(minutes=10),
            ),
            action=CreateAttendanceWindowAction(
                type="create_attendance_window",
                activity_id=42,
                session_id=501,
                attendance_mode="STATIC_QR",
                is_live=False,
                opens_at=WED_14PM_CST,
                closes_at=WED_14PM_CST + timedelta(minutes=30),
            ),
        )

    # 9. stale_policy='auto_shift_only' rejected on versioned or activity-linked notice
    with pytest.raises(ValidationError, match="auto_shift_only"):
        ScheduleActionAction(
            type="schedule_action",
            title="Bad policy",
            trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
            action=PublishActivityAction(
                type="publish_activity", activity_id=42, expected_version="act-1"
            ),
            stale_policy="auto_shift_only",
        )

    # 10. Schedule Management Bundle: duplicate target & parent-cancel + child-mutate conflict
    parent_id = str(uuid4())
    child_id = str(uuid4())
    with pytest.raises(ValueError, match="duplicate_schedule_target"):
        canonicalize_v2_actions(
            [
                CancelScheduledActionAction(
                    type="cancel_scheduled_action",
                    scheduled_action_id=parent_id,
                    expected_edit_rev=1,
                ),
                ResumeScheduledActionAction(
                    type="resume_scheduled_action",
                    scheduled_action_id=parent_id,
                    expected_edit_rev=1,
                ),
            ]
        )

    with pytest.raises(ValueError, match="conflicting_schedule_bundle"):
        canonicalize_v2_actions(
            [
                CancelScheduledActionAction(
                    type="cancel_scheduled_action",
                    scheduled_action_id=parent_id,
                    expected_edit_rev=1,
                ),
                RescheduleScheduledActionAction(
                    type="reschedule_scheduled_action",
                    scheduled_action_id=child_id,
                    expected_edit_rev=1,
                    delay_minutes=15,
                ),
            ],
            schedule_parent_map={parent_id: None, child_id: parent_id},
        )

    # 11. Mixing schedule_action with schedule management or immediate actions rejected!
    with pytest.raises(ValueError, match="mixed_execution_bundle"):
        canonicalize_v2_actions(
            [
                pub_step,
                CancelScheduledActionAction(
                    type="cancel_scheduled_action",
                    scheduled_action_id=parent_id,
                    expected_edit_rev=1,
                ),
            ]
        )
    with pytest.raises(ValueError, match="mixed_execution_bundle"):
        canonicalize_v2_actions(
            [
                pub_step,
                PublishActivityAction(
                    type="publish_activity", activity_id=99, expected_version="act-9"
                ),
            ]
        )


# ------------------------------------------------------------------
# D. Widened DTOs (extra="forbid") & CoreClient Scheduled-Action Reads
# ------------------------------------------------------------------


async def test_widened_dtos_extra_forbid_and_core_client_scheduled_actions() -> None:
    """Verify widened DTOs, CoreClient schedules:read scope, 404, 403, and extra='forbid'."""
    fake = FakeCore(now=T0)
    pair = generate_keypair("ai-sched-k1")
    fake._ai_public_key = pair.public_key  # noqa: SLF001

    fake.add_organizer(
        OrganizerContext(
            user_id="u-pres-1",
            name="Chandra",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[
                OrganizerOrgContext(
                    org_id=12,
                    name="CESS",
                    role="PRESIDENT",
                    is_acting=False,
                    powers=[
                        "personal_assistant.use",
                        "activity.read_internal",
                        "activity.publish",
                        "group_notice.send",
                    ],
                ),
                OrganizerOrgContext(
                    org_id=19,
                    name="Robotics Club",
                    role="PRESIDENT",
                    is_acting=False,
                    powers=["personal_assistant.use", "activity.read_internal"],
                ),
            ],
        )
    )
    fake.add_organizer_activity(_sample_activity_detail())
    sa = _sample_scheduled_action()
    fake.add_scheduled_action(sa)

    def _sign(scopes: frozenset[str]) -> str:
        return sign_ai_token(
            private_key=pair.private_key,
            kid=pair.kid,
            issuer="campusly-ai",
            scopes=scopes,
            now=T0,
        )

    client = CoreClient(httpx.AsyncClient(transport=fake.transport), "http://core.test", _sign)

    # 1. OrganizerActivityDetail.facts_version
    detail = await client.organizer_activity(42, actor_id="u-pres-1")
    assert detail is not None and detail.facts_version == FACTS_V1

    # 2. list_scheduled_actions & get_scheduled_action (schedules:read + X-Campusly-Actor-Id)
    listed = await client.list_scheduled_actions(
        12, actor_id="u-pres-1", status="paused_stale", activity_id=42, limit=20
    )
    assert listed.total == 1
    assert listed.items[0].id == sa.id
    assert listed.items[0].edit_rev == 3

    fetched = await client.get_scheduled_action(12, sa.id, actor_id="u-pres-1")
    assert fetched is not None
    assert fetched.id == sa.id
    assert len(fetched.events) == 1
    assert fetched.events[0].event_type == "paused_stale"

    # 404 -> None for missing ID or authorized-but-mismatched org; 403 -> CorePermissionDenied
    assert await client.get_scheduled_action(12, str(uuid4()), actor_id="u-pres-1") is None
    assert await client.get_scheduled_action(19, sa.id, actor_id="u-pres-1") is None
    with pytest.raises(CorePermissionDenied):
        await client.get_scheduled_action(99, sa.id, actor_id="u-pres-1")

    # Verify exact scopes & actor header
    sched_scopes = [s for s in fake.recorded_scopes if "/scheduled-actions" in s[0]]
    assert all(scopes == frozenset({"schedules:read"}) for _, scopes in sched_scopes)

    # 3. ValidateProposalResult.expected_facts_versions & HydratedEntities.scheduled_actions
    val = await client.validate_proposal(
        12,
        [
            ResumeScheduledActionAction(
                type="resume_scheduled_action",
                scheduled_action_id=sa.id,
                expected_edit_rev=sa.edit_rev,
            )
        ],
        actor_id="u-pres-1",
    )
    assert val.valid is True
    assert len(val.hydrated_entities.scheduled_actions) == 1
    assert val.hydrated_entities.scheduled_actions[0].edit_rev == 3

    # 4. ProposalExecutionResultOut widened fields
    exec_out = ProposalExecutionResultOut.model_validate(
        {
            "summary": "Scheduled 1 action.",
            "scheduled_action_ids": [sa.id],
            "cancelled_scheduled_action_ids": [],
            "resumed_scheduled_action_ids": [],
        }
    )
    assert exec_out.scheduled_action_ids == [sa.id]

    # 5. extra="forbid" fails closed if Core accidentally leaks internal `delivery_progress`!
    fake.extra_v2_fields["scheduled_action_detail"] = {"delivery_progress": {"delivered_cids": []}}
    with pytest.raises(CoreContractError):
        await client.get_scheduled_action(12, sa.id, actor_id="u-pres-1")

    # 6. Revoked user gets CorePermissionDenied
    fake.revoked_users.add("u-pres-1")
    with pytest.raises(CorePermissionDenied):
        await client.list_scheduled_actions(12, actor_id="u-pres-1")


# ------------------------------------------------------------------
# E. Flag OFF vs ON Gating, Tools, Prompts, Powers, Enrichment & Diffs
# ------------------------------------------------------------------


async def test_scheduler_feature_flag_gating_tools_prompts_and_chip_flow(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Slice 1 flag OFF isolates tools/prompts/schema/dispatch; flag ON enables full flow."""
    # 1. Default OFF + env var CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED=true
    monkeypatch.delenv("CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED", raising=False)
    assert Settings(_env_file=None).scheduler_slice1_enabled is False
    monkeypatch.setenv("CAMPUSLY_AI_SCHEDULER_SLICE1_ENABLED", "true")
    assert Settings(_env_file=None).scheduler_slice1_enabled is True

    # 2. Prompt gating
    assert build_personal_assistant_system_prompt(scheduler_slice1_enabled=False) == (
        PERSONAL_ASSISTANT_SYSTEM_PROMPT
    )
    prompt_on = build_personal_assistant_system_prompt(scheduler_slice1_enabled=True)
    assert SCHEDULER_SLICE1_PROMPT_ADDENDUM in prompt_on
    assert "Review and resume scheduled action <uuid>" in prompt_on
    assert "Cancel scheduled action <uuid>" in prompt_on

    # 3. Gateway tool & schema registration OFF vs ON
    off_settings = settings.model_copy(update={"scheduler_slice1_enabled": False})
    on_settings = settings.model_copy(update={"scheduler_slice1_enabled": True})

    seen_tools_off: list[str] = []

    def off_responder(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen_tools_off.extend(t.name for t in info.function_tools)
        output_tool = info.output_tools[0].name
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=output_tool,
                    args={
                        "mode": "reply",
                        "headline": "Not enabled",
                        "reply_text": "Ok.",
                    },
                )
            ]
        )

    sa = _sample_scheduled_action(action_type="post_group_notice", edit_rev=4)
    fake_core = FakeCore(now=T0)
    org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="PRESIDENT",
        is_acting=False,
        powers=[
            "personal_assistant.use",
            "activity.read_internal",
            "activity.publish",
            "group_notice.send",
        ],
    )
    fake_core.add_organizer(
        OrganizerContext(
            user_id="u-pres-1",
            name="Chandra",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[org],
        )
    )
    fake_core.add_organizer_activity(_sample_activity_detail())
    fake_core.add_scheduled_action(sa)

    now = [T0]
    deps_off = _make_deps(
        off_settings, session_factory, fake_core, FakeMessaging(now=T0), FakeGateway(), now=now
    )
    tools_off = _ScopedPersonalTools(
        deps=deps_off,
        owner_user_id="u-pres-1",
        org_powers={12: frozenset(org.powers)},
        org_names={12: "CESS"},
        org_contexts={12: org},
        now_utc=T0,
        tz_name="Asia/Shanghai",
    )

    msg = ChatMessage(
        id=uuid4(),
        seq=1,
        sender="human:u-pres-1",
        text=f"Review and resume scheduled action {sa.id}",
        created_at=T0,
    )
    pa_ctx = PersonalDmContext(
        owner_user_id="u-pres-1",
        owner_name="Chandra",
        conversation_id=uuid4(),
        default_timezone="Asia/Shanghai",
        now_utc=T0,
        organizations=[org],
        messages=[msg],
        recent=[msg],
    )

    gw_off = PydanticAIGateway(off_settings, model_override=FunctionModel(off_responder))
    await gw_off.personal_assistant(pa_ctx, tools=tools_off)
    assert "list_scheduled_actions" not in seen_tools_off
    assert "get_scheduled_action" not in seen_tools_off

    # Flag OFF blocks _ScopedPersonalTools read & validate_proposal deterministically!
    assert tools_off.tool_permission_error("list_scheduled_actions", org_id=12) == {
        "error": "feature_disabled",
        "message": "Scheduled actions are not enabled yet.",
    }
    val_off = await tools_off.validate_proposal(
        12,
        [
            ScheduleActionAction(
                type="schedule_action",
                title="Blocked",
                trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
                action=PublishActivityAction(
                    type="publish_activity", activity_id=42, expected_version="act-1"
                ),
            )
        ],
    )
    assert val_off.valid is False
    assert val_off.errors[0].code == "feature_disabled"
    assert fake_core.validate_calls == []

    # 4. Flag ON: notification chip flow calls get_scheduled_action and drafts resume with edit_rev!
    seen_tools_on: list[str] = []

    def chip_responder(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if len(messages) == 1:
            seen_tools_on.extend(t.name for t in info.function_tools)
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="get_scheduled_action",
                        args={"org_id": 12, "scheduled_action_id": sa.id},
                    )
                ]
            )
        output_tool = info.output_tools[0].name
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=output_tool,
                    args={
                        "mode": "propose",
                        "org_id": 12,
                        "reply_text": "Ready to resume your reminder for Tue 29 Dec, 10:00.",
                        "actions": [
                            {
                                "type": "resume_scheduled_action",
                                "scheduled_action_id": sa.id,
                                "expected_edit_rev": 4,
                            }
                        ],
                    },
                )
            ]
        )

    deps_on = _make_deps(
        on_settings, session_factory, fake_core, FakeMessaging(now=T0), FakeGateway(), now=now
    )
    tools_on = _ScopedPersonalTools(
        deps=deps_on,
        owner_user_id="u-pres-1",
        org_powers={12: frozenset(org.powers)},
        org_names={12: "CESS"},
        org_contexts={12: org},
        now_utc=T0,
        tz_name="Asia/Shanghai",
    )
    gw_on = PydanticAIGateway(on_settings, model_override=FunctionModel(chip_responder))
    dec = await gw_on.personal_assistant(pa_ctx, tools=tools_on)
    assert "list_scheduled_actions" in seen_tools_on
    assert "get_scheduled_action" in seen_tools_on
    assert dec.mode == "propose"
    assert len(dec.actions) == 1
    assert isinstance(dec.actions[0], ResumeScheduledActionAction)
    assert dec.actions[0].expected_edit_rev == 4

    # 5. Drafting enrichment auto-populates expected_resolved_run_at, expected_facts_version & rev!
    cid = str(uuid4())
    val_enriched = await tools_on.validate_proposal(
        12,
        [
            {
                "type": "schedule_action",
                "title": "24h Reminder",
                "trigger": {
                    "type": "relative_to_event",
                    "activity_id": 42,
                    "session_id": 501,
                    "anchor": "session_start",
                    "offset_minutes": -1440,
                },
                "action": {
                    "type": "post_group_notice",
                    "conversation_ids": [cid],
                    "text": "Starts tomorrow!",
                    "linked_activity_id": 42,
                },
            }
        ],
    )
    assert val_enriched.valid is True
    sent_action = fake_core.validate_calls[-1][2][0]
    assert sent_action["trigger"]["expected_resolved_run_at"] == "2026-12-29T06:00:00Z"
    assert sent_action["action"]["expected_facts_version"] == FACTS_V1

    # Also auto-populates expected_edit_rev for management drafts!
    val_cancel = await tools_on.validate_proposal(
        12,
        [{"type": "cancel_scheduled_action", "scheduled_action_id": sa.id}],
    )
    assert val_cancel.valid is True
    assert fake_core.validate_calls[-1][2][0]["expected_edit_rev"] == 4


async def test_required_power_for_action_and_dm_end_to_end_flag_and_power_gating(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify required_power_for_action descent, owner cancel vs resume inner power, & flag OFF."""
    sid = str(uuid4())
    cid = str(uuid4())
    gid = str(uuid4())

    # 1. Direct unit checks on required_power_for_action
    assert (
        required_power_for_action(
            ScheduleActionAction(
                type="schedule_action",
                title="Pub",
                trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
                action=PublishActivityAction(
                    type="publish_activity", activity_id=42, expected_version="act-1"
                ),
            )
        )
        == "activity.publish"
    )
    assert (
        required_power_for_action(
            ScheduleActionAction(
                type="schedule_action",
                title="Notice",
                trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
                action=SchedulablePostGroupNoticeAction(
                    type="post_group_notice", conversation_ids=[cid], text="Hi"
                ),
            )
        )
        == "group_notice.send"
    )
    assert (
        required_power_for_action(
            ScheduleActionAction(
                type="schedule_action",
                title="KB",
                trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
                action=RemoveGroupKnowledgeAction(
                    type="remove_group_knowledge", group_id=gid, item_id=1
                ),
            )
        )
        == "group_assistant.manage"
    )
    assert (
        required_power_for_action(
            CancelScheduledActionAction(
                type="cancel_scheduled_action", scheduled_action_id=sid, expected_edit_rev=1
            ),
            scheduled_action_types={sid: "publish_activity"},
        )
        == "personal_assistant.use"
    )
    assert (
        required_power_for_action(
            ResumeScheduledActionAction(
                type="resume_scheduled_action", scheduled_action_id=sid, expected_edit_rev=1
            ),
            scheduled_action_types={sid: "publish_activity"},
        )
        == "activity.publish"
    )
    assert (
        required_power_for_action(
            RescheduleScheduledActionAction(
                type="reschedule_scheduled_action",
                scheduled_action_id=sid,
                expected_edit_rev=1,
                delay_minutes=5,
            ),
            scheduled_action_types={sid: "post_group_notice"},
        )
        == "group_notice.send"
    )
    with pytest.raises(ValueError, match="Unsupported SchedulableAction"):
        required_power_for_action({"type": "schedule_action", "action": {"type": "delete_session"}})

    # 2. Full DM turn: flag OFF rejects schedule_action; flag ON enforces inner power on resume
    #    while allowing owner cancel with only personal_assistant.use + activity.read_internal!
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    member_org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="MEMBER",
        is_acting=False,
        powers=["personal_assistant.use", "activity.read_internal"],  # No activity.publish!
    )
    fake_core.add_organizer(
        OrganizerContext(
            user_id="u-mem-1",
            name="Radha",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[member_org],
        )
    )
    sa_pub = _sample_scheduled_action(
        sched_id=sid, action_type="publish_activity", status="paused_stale", edit_rev=2
    )
    fake_core.add_scheduled_action(sa_pub)

    dm_conv = uuid4()
    fake_msg.add_group(dm_conv, {"human:u-mem-1", "agent:pa-u-mem-1"}, kind="direct")
    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(user_id="u-mem-1", conversation_id=dm_conv, agent_sub="pa-u-mem-1")
            )

    # Turn 1: flag OFF blocks schedule_action
    gw = FakeGateway(
        personal=[
            PersonalAssistantDecision(
                mode="propose",
                org_id=12,
                reply_text="Cancelling schedule.",
                actions=[
                    CancelScheduledActionAction(
                        type="cancel_scheduled_action",
                        scheduled_action_id=sid,
                        expected_edit_rev=2,
                    )
                ],
            ),
            PersonalAssistantDecision(
                mode="propose",
                org_id=12,
                reply_text="Resuming schedule.",
                actions=[
                    ResumeScheduledActionAction(
                        type="resume_scheduled_action",
                        scheduled_action_id=sid,
                        expected_edit_rev=2,
                    )
                ],
            ),
            PersonalAssistantDecision(
                mode="propose",
                org_id=12,
                reply_text="Ready to cancel.",
                actions=[
                    CancelScheduledActionAction(
                        type="cancel_scheduled_action",
                        scheduled_action_id=sid,
                        expected_edit_rev=2,
                    )
                ],
            ),
        ]
    )
    now = [T0]
    off_cfg = settings.model_copy(
        update={
            "scheduler_slice1_enabled": False,
            "dm_coalesce_complete_seconds": 0.0,
            "dm_coalesce_seconds": 0.0,
        }
    )
    deps_off = _make_deps(off_cfg, session_factory, fake_core, fake_msg, gw, now=now)
    consumer = F8Consumer()
    await consumer.ensure_subscription("pa-u-mem-1", deps_off)
    fake_msg.post(dm_conv, "human:u-mem-1", f"Cancel scheduled action {sid}")
    await tick(deps_off, now=T0, f8_consumer=consumer)
    assert fake_msg._rooms[dm_conv].messages[-1].metadata["headline"] == "Not available yet"  # type: ignore[index]

    # Turn 2: flag ON -> resume blocked because activity.publish is missing!
    on_cfg = off_cfg.model_copy(update={"scheduler_slice1_enabled": True})
    deps_on = _make_deps(on_cfg, session_factory, fake_core, fake_msg, gw, now=now)
    fake_msg.post(dm_conv, "human:u-mem-1", f"Review and resume scheduled action {sid}")
    await tick(deps_on, now=T0, f8_consumer=consumer)
    resume_reply = fake_msg._rooms[dm_conv].messages[-1]
    assert resume_reply.metadata is not None
    assert resume_reply.metadata["headline"] == "Permission required"
    assert "activity.publish" in resume_reply.metadata["body"]

    # Turn 3: flag ON -> cancel SUCCEEDS because owner only needs personal_assistant.use!
    fake_msg.post(dm_conv, "human:u-mem-1", f"Cancel scheduled action {sid}")
    await tick(deps_on, now=T0, f8_consumer=consumer)
    cancel_card = fake_msg._rooms[dm_conv].messages[-1]
    assert cancel_card.metadata is not None
    assert cancel_card.metadata["kind"] == "proposal"
    assert cancel_card.metadata["proposalKind"] == "cancel_scheduled_action"
    assert "Tue 29 Dec, 10:00" in cancel_card.metadata["summary"]


def test_proposals_diff_and_presentation_render_asia_shanghai_local_times() -> None:
    """Verify summaries and revision diffs render exact Asia/Shanghai local campus times."""
    cid = str(uuid4())
    sid = str(uuid4())
    hydrated = HydratedEntities(
        activities=[
            HydratedActivity(
                id=42, title="Code Sprint 2026", status="DRAFT", facts_version=FACTS_V1
            )
        ],
        scheduled_actions=[
            HydratedScheduledActionOut(
                id=sid,
                title="Code Sprint 24h reminder",
                edit_rev=2,
                action_type="post_group_notice",
                status="paused_stale",
                trigger_type="relative_to_event",
                run_at=TUE_10AM_CST,
                run_at_local_label="Tue 29 Dec, 10:00",
                linked_activity_id=42,
                pause_reason="activity_facts_changed",
            )
        ],
    )

    # 1. Single relative_to_event schedule_action
    rel_act = serialize_v2_action(
        ScheduleActionAction(
            type="schedule_action",
            title="Code Sprint reminder",
            trigger=RelativeToEventTrigger(
                type="relative_to_event",
                activity_id=42,
                anchor="activity_start",
                offset_minutes=-1440,
                expected_resolved_run_at=TUE_10AM_CST,
            ),
            action=SchedulablePostGroupNoticeAction(
                type="post_group_notice",
                conversation_ids=[cid],
                text="Starts tomorrow!",
                linked_activity_id=42,
                expected_facts_version=FACTS_V1,
            ),
        )
    )
    kind, title, summary = build_proposal_presentation(
        [rel_act], hydrated=hydrated, tz_name="Asia/Shanghai"
    )
    assert kind == "schedule_action"
    assert "Code Sprint reminder" in title
    assert "1d before Code Sprint 2026 start · Tue 29 Dec, 10:00" in summary

    # 2. Revision diff on schedule_action renders old -> new local campus time + notice text diff
    rel_act_v2 = serialize_v2_action(
        ScheduleActionAction(
            type="schedule_action",
            title="Code Sprint reminder",
            trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
            action=SchedulablePostGroupNoticeAction(
                type="post_group_notice",
                conversation_ids=[cid],
                text="Updated room: Hall C305!",
                linked_activity_id=42,
                expected_facts_version=FACTS_V1,
            ),
        )
    )
    diffs = compute_changes_from_previous([rel_act], [rel_act_v2], tz_name="Asia/Shanghai")
    assert any("Mon 28 Dec, 10:00" in d and "Tue 29 Dec, 10:00" in d for d in diffs)
    assert any("Notice text:" in d for d in diffs)

    # 3. Chained 2-step bundle presentation
    pub_act = serialize_v2_action(
        ScheduleActionAction(
            type="schedule_action",
            step_ref="pub",
            title="Publish Code Sprint",
            trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
            action=PublishActivityAction(
                type="publish_activity", activity_id=42, expected_version="act-1"
            ),
        )
    )
    chain_notice = serialize_v2_action(
        ScheduleActionAction(
            type="schedule_action",
            title="Announce launch",
            trigger=AfterScheduleTrigger(type="after_schedule", depends_on_ref="pub"),
            action=SchedulablePostGroupNoticeAction(
                type="post_group_notice",
                conversation_ids=[cid],
                text="Now live!",
                linked_activity_id=42,
                expected_facts_version=FACTS_V1,
                include_parent_created_group=True,
            ),
        )
    )
    b_kind, b_title, b_summary = build_proposal_presentation(
        [pub_act, chain_notice], hydrated=hydrated, tz_name="Asia/Shanghai"
    )
    assert b_kind == "action_bundle"
    assert b_title == "Schedule 2 actions"
    assert "Mon 28 Dec, 10:00" in b_summary
    assert "+1 chained step" in b_summary

    # 4. Reschedule & Resume & Member-request scheduled action presentations
    resched_act = serialize_v2_action(
        RescheduleScheduledActionAction(
            type="reschedule_scheduled_action",
            scheduled_action_id=sid,
            expected_edit_rev=2,
            trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        )
    )
    _, r_title, r_summary = build_proposal_presentation(
        [resched_act], hydrated=hydrated, tz_name="Asia/Shanghai"
    )
    assert "Code Sprint 24h reminder" in r_title
    assert "Tue 29 Dec, 10:00 → Mon 28 Dec, 10:00" in r_summary

    mreq_sched = serialize_v2_action(
        SubmitPresidentRequestAction(
            type="submit_president_request",
            reason="Ready to publish Monday",
            requested_action=ScheduleActionRequestPayload(
                type="schedule_action",
                title="Publish Code Sprint Monday",
                trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
                action=PublishActivityRequestPayload(
                    type="publish_activity", activity_id=42, expected_version="act-1"
                ),
            ),
        )
    )
    m_kind, m_title, m_summary = build_proposal_presentation(
        [mreq_sched], hydrated=hydrated, tz_name="Asia/Shanghai"
    )
    assert m_kind == "submit_president_request"
    assert "Publish Code Sprint Monday" in m_title
    assert "Mon 28 Dec, 10:00" in m_summary


# ------------------------------------------------------------------
# F. Member-Request Scheduled Action Flow (Real Postgres)
# ------------------------------------------------------------------


async def test_member_request_wrapping_schedule_action_persist_approve_and_cancel(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    """Verify submit_president_request(schedule_action) P1 + P2 lifecycle on real PostgreSQL."""
    core_pair, _ = core_keypair
    clock_now = [T0]
    off_app = create_app(
        settings.model_copy(update={"scheduler_slice1_enabled": False}),
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    app = create_app(
        settings.model_copy(update={"scheduler_slice1_enabled": True}),
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    transport = ASGITransport(app=app)

    pres_conv = uuid4()
    mem_conv = uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    PersonalDm(
                        user_id="u-pres-1",
                        conversation_id=pres_conv,
                        agent_sub="pa-u-pres-1",
                    ),
                    PersonalDm(
                        user_id="u-mem-1",
                        conversation_id=mem_conv,
                        agent_sub="pa-u-mem-1",
                    ),
                ]
            )

    # 1. Member's self proposal P1 wrapping submit_president_request(schedule_action)
    p1_action = serialize_v2_action(
        SubmitPresidentRequestAction(
            type="submit_president_request",
            reason="Schedule publish for Monday 10:00",
            requested_action=ScheduleActionRequestPayload(
                type="schedule_action",
                title="Publish Code Sprint Monday",
                trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
                action=PublishActivityRequestPayload(
                    type="publish_activity",
                    activity_id=42,
                    expected_version="act-1122334455667788",
                    create_group=True,
                ),
            ),
        )
    )
    async with session_factory() as session:
        async with session.begin():
            p1, p1_rev, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-mem-1",
                conversation_id=mem_conv,
                org_id=12,
                org_name="CESS",
                actions=[p1_action],
                allowed_variants=["execute"],
                preferred_variant="execute",
                publish_blockers=[],
                warnings=[],
                expected_versions={"42": "act-1122334455667788"},
                hydrated_entities=HydratedEntities(
                    activities=[
                        HydratedActivity(
                            id=42, title="Code Sprint 2026", status="DRAFT", facts_version=FACTS_V1
                        )
                    ]
                ),
                kind="submit_president_request",
                title="Request schedule: Publish Code Sprint Monday",
                summary="Ask President to schedule · Mon 28 Dec, 10:00",
                mode="propose",
                now=T0,
            )
            p1_id = p1.id
            assert p1_rev.actions == [p1_action]

            # Verify member can also cancel their active scheduled member-request draft cleanly
            cancelled_p1 = await cancel_active_proposal(session, "u-mem-1", now=T0)
            assert cancelled_p1 is not None and cancelled_p1.status == "cancelled"

    # 2. Core hands off P2 (`kind="schedule_action"`) via POST /v1/proposals/member-request
    p2_sched_action = serialize_v2_action(
        ScheduleActionAction(
            type="schedule_action",
            title="Publish Code Sprint Monday",
            trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
            action=PublishActivityAction(
                type="publish_activity",
                activity_id=42,
                expected_version="act-1122334455667788",
                create_group=True,
            ),
        )
    )
    mem_write = _auth_header(core_pair, scope="proposals:write", actor_id="u-mem-1")
    pres_write = _auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1")
    created_sched_id = str(uuid4())

    p2_req_json = {
        "source_proposal_id": f"{p1_id}:1",
        "owner_user_id": "u-pres-1",
        "conversation_id": str(pres_conv),
        "org_id": 12,
        "org_name": "CESS",
        "requested_by_user_id": "u-mem-1",
        "requested_by_name": "Radha",
        "request_reason": "Schedule publish for Monday 10:00",
        "kind": "schedule_action",
        "title": "Schedule: Publish Code Sprint Monday",
        "summary": "Mon 28 Dec, 10:00 · Publish Code Sprint 2026",
        "actions": [p2_sched_action],
        "allowed_variants": ["execute"],
        "preferred_variant": "execute",
        "expected_versions": {"42": "act-1122334455667788"},
        "hydrated_entities": HydratedEntities(
            activities=[
                HydratedActivity(
                    id=42, title="Code Sprint 2026", status="DRAFT", facts_version=FACTS_V1
                )
            ]
        ).model_dump(mode="json"),
        "warnings": [],
    }

    # Flag OFF blocks schedule_action member-request handoffs so older APKs never see them!
    async with AsyncClient(
        transport=ASGITransport(app=off_app), base_url="http://ai.test"
    ) as off_client:
        r_disabled = await off_client.post(
            "/v1/proposals/member-request",
            headers=mem_write,
            json=p2_req_json,
        )
        assert r_disabled.status_code == 409
        assert r_disabled.json()["error"] == "feature_disabled"

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        r_p2 = await client.post(
            "/v1/proposals/member-request",
            headers=mem_write,
            json=p2_req_json,
        )
        assert r_p2.status_code == 201, r_p2.text
        p2_id = r_p2.json()["proposal_id"]
        assert r_p2.json()["kind"] == "schedule_action"
        assert r_p2.json()["origin"] == "member_request"

        # Worker posts President's inbound card
        core = FakeCore(now=T0)
        messaging = FakeMessaging(now=T0)
        messaging.add_group(pres_conv, ["human:u-pres-1", "agent:pa-u-pres-1"], kind="direct")
        messaging.add_group(mem_conv, ["human:u-mem-1", "agent:pa-u-mem-1"], kind="direct")
        deps = _make_deps(settings, session_factory, core, messaging, FakeGateway(), now=clock_now)
        await tick(deps, now=T0)

        pres_card = messaging._rooms[pres_conv].messages[-1]
        assert pres_card.metadata is not None
        assert pres_card.metadata["proposalKind"] == "schedule_action"
        assert pres_card.metadata["origin"] == "member_request"

        # President approves P2 -> finalize-decision returns scheduled_action_ids + dual DMs!
        r_begin = await client.post(
            f"/v1/proposals/{p2_id}/begin-decision",
            headers=pres_write,
            json={"revision": 1, "decision": "approve", "variant": "execute"},
        )
        assert r_begin.status_code == 200
        expected_hash = compute_proposal_content_hash(
            proposal_id=p2_id,
            revision=1,
            org_id=12,
            variant="execute",
            actions=[p2_sched_action],
        )
        assert r_begin.json()["content_hash"] == expected_hash

        r_fin = await client.post(
            f"/v1/proposals/{p2_id}/finalize-decision",
            headers=pres_write,
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "execute",
                "receipt_id": str(uuid4()),
                "content_hash": expected_hash,
                "execution_status": "succeeded",
                "execution_result": {
                    "summary": "Scheduled Publish Code Sprint for Mon 28 Dec, 10:00.",
                    "activity_id": 42,
                    "scheduled_action_ids": [created_sched_id],
                },
            },
        )
        assert r_fin.status_code == 200, r_fin.text
        assert r_fin.json()["execution_result"]["scheduled_action_ids"] == [created_sched_id]

        await tick(deps, now=T0)
        mem_conf = messaging._rooms[mem_conv].messages[-1]
        assert mem_conf.metadata is not None
        assert mem_conf.metadata["headline"] == "Approved by President"
        assert mem_conf.metadata["proposalId"] == str(p1_id)
        assert p2_id not in str(mem_conf.metadata)

        # Second member-request schedule declined by President -> requester notified cleanly
        p1_decline = str(uuid4())
        r_p2_dec = await client.post(
            "/v1/proposals/member-request",
            headers=mem_write,
            json={
                "source_proposal_id": f"{p1_decline}:1",
                "owner_user_id": "u-pres-1",
                "conversation_id": str(pres_conv),
                "org_id": 12,
                "org_name": "CESS",
                "requested_by_user_id": "u-mem-1",
                "requested_by_name": "Radha",
                "request_reason": "Schedule reminder",
                "kind": "schedule_action",
                "title": "Schedule: Reminder",
                "summary": "Mon 28 Dec, 10:00 · Post notice",
                "actions": [p2_sched_action],
                "allowed_variants": ["execute"],
                "preferred_variant": "execute",
                "expected_versions": {"42": "act-1122334455667788"},
                "hydrated_entities": HydratedEntities().model_dump(mode="json"),
                "warnings": [],
            },
        )
        assert r_p2_dec.status_code == 201
        p2_dec_id = r_p2_dec.json()["proposal_id"]

        r_b_dec = await client.post(
            f"/v1/proposals/{p2_dec_id}/begin-decision",
            headers=pres_write,
            json={"revision": 1, "decision": "cancel"},
        )
        assert r_b_dec.status_code == 200
        cancel_hash = compute_proposal_content_hash(
            proposal_id=p2_dec_id,
            revision=1,
            org_id=12,
            variant="cancel",
            actions=r_b_dec.json()["actions"],
        )
        r_f_dec = await client.post(
            f"/v1/proposals/{p2_dec_id}/finalize-decision",
            headers=pres_write,
            json={
                "revision": 1,
                "decision": "cancel",
                "variant": None,
                "receipt_id": str(uuid4()),
                "content_hash": cancel_hash,
                "execution_status": "cancelled",
            },
        )
        assert r_f_dec.status_code == 200

        await tick(deps, now=T0)
        dec_msg = messaging._rooms[mem_conv].messages[-1]
        assert dec_msg.metadata is not None
        assert dec_msg.metadata["headline"] == "Declined by President"
        assert dec_msg.metadata["proposalId"] == p1_decline
        assert p2_dec_id not in str(dec_msg.metadata)

    # Confirm scheduled_action_id persisted cleanly in DB execution_result JSONB
    async with session_factory() as session:
        prop_row = await session.get(Proposal, UUID(p2_id))
        assert prop_row is not None
        assert prop_row.execution_result is not None
        assert prop_row.execution_result["scheduled_action_ids"] == [created_sched_id]


def test_scheduled_volunteer_disambiguation_guard() -> None:
    """Scheduled assign_session_volunteers still triggers deterministic disambiguation."""
    from campusly_ai.agents.personal_validation import check_ambiguous_volunteer_selection

    candidates = [
        StudentSearchItem(
            student_id=11, university_id="STU-001", name="Krishna Roy", department="CST", year=3
        ),
        StudentSearchItem(
            student_id=12, university_id="STU-002", name="Krishna Murthi", department="AI", year=2
        ),
    ]
    sched_vol = ScheduleActionAction(
        type="schedule_action",
        title="Assign Krishna Roy tomorrow",
        trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        action=AssignSessionVolunteersAction(
            type="assign_session_volunteers",
            activity_id=42,
            session_id=501,
            student_ids=[11],
        ),
    )
    msg = ChatMessage(
        id=uuid4(),
        seq=1,
        sender="human:u-pres-1",
        text="Schedule assigning Krishna as volunteer tomorrow at 10am",
        created_at=T0,
    )
    res = check_ambiguous_volunteer_selection(
        [sched_vol],
        search_results_by_query={"Krishna": candidates},
        user_messages=[msg],
        recent_messages=[],
    )
    assert res is not None
    prompt, chips = res
    assert "Krishna" in prompt
    assert len(chips) == 2


async def test_notification_error_handling_410_401_403_404_5xx_and_poison_payloads(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    """Verify notification handler handles 410 defer, 401/5xx retry, 403/404/poison cleanly."""
    from campusly_ai.messaging.models import MAX_SAFE_INT

    core_pair, _ = core_keypair
    clock_now = [T0]
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    notify_hdr = _auth_header(core_pair, scope="personal_dms:notify", actor_id=None)

    dm_conv = uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(user_id="u-err-1", conversation_id=dm_conv, agent_sub="pa-u-err-1")
            )

    # 1. API rejects NUL byte, lone surrogate, and out-of-safe-int activity_id with 422
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ai.test") as client:
        for bad_override in (
            {"headline": "Bad\x00headline"},
            {"body": "Bad\x00body"},
            {"activity_id": MAX_SAFE_INT + 1},
            {"suggestions": [{"label": "Bad\x00chip", "message": "ok"}]},
        ):
            r_bad = await client.post(
                "/v1/personal-dms/u-err-1/notifications",
                headers=notify_hdr,
                json={
                    "idempotency_key": f"sae-bad-{uuid4()}",
                    "headline": "Ok",
                    "body": "Ok",
                    "severity": "info",
                    **bad_override,
                },
            )
            assert r_bad.status_code == 422

        # Enqueue one valid notification to exercise 410 -> defer -> retry delivery!
        key_410 = f"sae-410-{uuid4()}"
        r_ok = await client.post(
            "/v1/personal-dms/u-err-1/notifications",
            headers=notify_hdr,
            json={
                "idempotency_key": key_410,
                "headline": "Paused",
                "body": "Venue updated.",
                "severity": "warning",
            },
        )
        assert r_ok.status_code == 202

    core = FakeCore(now=T0)
    messaging = FakeMessaging(now=T0)
    messaging.add_group(dm_conv, ["human:u-err-1", "agent:pa-u-err-1"], kind="direct")
    deps = _make_deps(settings, session_factory, core, messaging, FakeGateway(), now=clock_now)

    # 2. 410 MessagingCursorExpired marks needs_resync=True and DEFERS (attempts stayed 0!)
    messaging.fail_next(410, "cursor_expired")
    assert await _execute_one(deps, now=T0) is True
    async with session_factory() as session:
        dm_row = await session.get(PersonalDm, "u-err-1")
        assert dm_row is not None and dm_row.needs_resync is True
        run_row = (
            await session.execute(select(Run).where(Run.dedupe_key == f"dm_notify:{key_410}"))
        ).scalar_one()
        assert run_row.status == "pending"
        assert run_row.attempts == 0

    # 3. 401 MessagingUnauthorized invalidates token and schedules backoff retry!
    messaging.fail_next(401, "invalid_credential")
    assert await _execute_one(deps, now=T0 + timedelta(seconds=10)) is True
    async with session_factory() as session:
        run_row = (
            await session.execute(select(Run).where(Run.dedupe_key == f"dm_notify:{key_410}"))
        ).scalar_one()
        assert run_row.status == "pending"
        assert run_row.attempts == 1
        assert run_row.last_error == "messaging_unavailable"

    # 4. 503 MessagingRetryable schedules backoff retry, then succeeds on next clean attempt!
    messaging.fail_next(503, "storage_unavailable")
    assert await _execute_one(deps, now=T0 + timedelta(seconds=20)) is True
    assert await _execute_one(deps, now=T0 + timedelta(seconds=40)) is True
    assert len(messaging._rooms[dm_conv].messages) == 1

    # 5. 403 MessagingScopeDenied, 404 MessagingUnavailable, and poison NUL DB payload terminate
    #    cleanly without crashing or wedging the worker!
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Run(
                        group_id=None,
                        personal_dm_user_id="u-err-1",
                        kind="personal_dm_notification",
                        dedupe_key=f"dm_notify:403-{uuid4()}",
                        sender="core",
                        payload={"headline": "H", "body": "B", "severity": "info"},
                        status="pending",
                        not_before=T0,
                    ),
                    Run(
                        group_id=None,
                        personal_dm_user_id="u-err-1",
                        kind="personal_dm_notification",
                        dedupe_key=f"dm_notify:404-{uuid4()}",
                        sender="core",
                        payload={"headline": "H", "body": "B", "severity": "info"},
                        status="pending",
                        not_before=T0,
                    ),
                    Run(
                        group_id=None,
                        personal_dm_user_id="u-err-1",
                        kind="personal_dm_notification",
                        dedupe_key=f"dm_notify:poison-{uuid4()}",
                        sender="core",
                        payload={
                            "headline": "Out of range",
                            "body": "Poison activity_id",
                            "severity": "info",
                            "activity_id": MAX_SAFE_INT + 1,
                        },
                        status="pending",
                        not_before=T0,
                    ),
                ]
            )
    messaging.fail_next(403, "scope_denied")
    messaging.fail_next(404, "unavailable")
    for _ in range(3):
        assert await _execute_one(deps, now=T0) is True
    assert await _execute_one(deps, now=T0) is False


async def test_scheduler_edge_validators_bool_coercion_uppercase_uuid_and_flag_off_schema(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify negative schema bounds, bool rejection, uppercase UUID cache, and flag-OFF schema."""
    from campusly_ai.agents.personal_models import PreSchedulerPersonalAssistantDecision

    cid = str(uuid4())
    sid = str(uuid4())

    # 1. PreSchedulerPersonalAssistantDecision rejects schedule_action at output-schema level!
    with pytest.raises(ValidationError):
        PreSchedulerPersonalAssistantDecision.model_validate(
            {
                "mode": "propose",
                "reply_text": "Scheduling",
                "actions": [
                    {
                        "type": "schedule_action",
                        "title": "Pub",
                        "trigger": {"type": "at_time", "run_at": MON_10AM_CST.isoformat()},
                        "action": {
                            "type": "publish_activity",
                            "activity_id": 42,
                            "expected_version": "act-1",
                        },
                    }
                ],
            }
        )

    # 2. RelativeToEventTrigger: session_id iff session anchor; offset bounds; bool rejection
    with pytest.raises(ValidationError, match="session_id is required"):
        RelativeToEventTrigger(
            type="relative_to_event",
            activity_id=42,
            anchor="session_start",
            offset_minutes=-60,
            expected_resolved_run_at=TUE_10AM_CST,
        )
    with pytest.raises(ValidationError, match="session_id must be omitted"):
        RelativeToEventTrigger(
            type="relative_to_event",
            activity_id=42,
            session_id=501,
            anchor="activity_start",
            offset_minutes=-60,
            expected_resolved_run_at=TUE_10AM_CST,
        )
    with pytest.raises(ValidationError):
        RelativeToEventTrigger.model_validate(
            {
                "type": "relative_to_event",
                "activity_id": True,
                "anchor": "activity_start",
                "offset_minutes": 0,
                "expected_resolved_run_at": TUE_10AM_CST.isoformat(),
            }
        )
    with pytest.raises(ValidationError):
        AfterScheduleTrigger.model_validate(
            {"type": "after_schedule", "depends_on_ref": "s1", "delay_minutes": True}
        )

    # 3. activity_mismatch on RelativeToEventTrigger + invalid include_parent_created_group
    with pytest.raises(ValidationError, match="activity_mismatch"):
        ScheduleActionAction(
            type="schedule_action",
            title="Mismatch",
            trigger=RelativeToEventTrigger(
                type="relative_to_event",
                activity_id=99,
                anchor="activity_start",
                offset_minutes=-60,
                expected_resolved_run_at=TUE_10AM_CST,
            ),
            action=PublishActivityAction(
                type="publish_activity", activity_id=42, expected_version="act-1"
            ),
        )
    with pytest.raises(ValidationError, match="include_parent_created_group"):
        ScheduleActionAction(
            type="schedule_action",
            title="Bad parent group flag",
            trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
            action=SchedulablePostGroupNoticeAction(
                type="post_group_notice",
                conversation_ids=[cid],
                text="Hi",
                include_parent_created_group=True,
            ),
        )

    # 4. Duplicate step_ref & Reschedule/Resume validator edges
    s_dup = ScheduleActionAction(
        type="schedule_action",
        step_ref="same_ref",
        title="Step A",
        trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
        action=SchedulablePostGroupNoticeAction(
            type="post_group_notice", conversation_ids=[cid], text="Hi"
        ),
    )
    with pytest.raises(ValueError, match="duplicate_step_ref"):
        canonicalize_v2_actions([s_dup, s_dup])

    with pytest.raises(ValidationError, match="At least one of"):
        RescheduleScheduledActionAction(
            type="reschedule_scheduled_action", scheduled_action_id=sid, expected_edit_rev=1
        )
    with pytest.raises(ValidationError, match="Cannot provide both"):
        RescheduleScheduledActionAction(
            type="reschedule_scheduled_action",
            scheduled_action_id=sid,
            expected_edit_rev=1,
            trigger=AtTimeTrigger(type="at_time", run_at=MON_10AM_CST),
            delay_minutes=10,
        )
    with pytest.raises(ValidationError, match="cannot be null"):
        ResumeScheduledActionAction.model_validate(
            {
                "type": "resume_scheduled_action",
                "scheduled_action_id": sid,
                "expected_edit_rev": 1,
                "trigger": None,
            }
        )

    # 5. Uppercase UUID lookup works in required_power_for_action & enrich_scheduler_draft_actions,
    #    and submit_president_request(schedule_action) enriches expected_resolved_run_at & facts!
    assert (
        required_power_for_action(
            {"type": "resume_scheduled_action", "scheduled_action_id": sid.upper()},
            scheduled_action_types={sid: "publish_activity"},
        )
        == "activity.publish"
    )
    fake_core = FakeCore(now=T0)
    org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="MEMBER",
        is_acting=False,
        powers=["personal_assistant.use", "activity.read_internal"],
    )
    fake_core.add_organizer(
        OrganizerContext(
            user_id="u-m1",
            name="Member",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[org],
        )
    )
    fake_core.add_organizer_activity(_sample_activity_detail())
    fake_core.add_scheduled_action(_sample_scheduled_action(sched_id=sid, edit_rev=7))
    on_cfg = settings.model_copy(update={"scheduler_slice1_enabled": True})
    deps = _make_deps(
        on_cfg, session_factory, fake_core, FakeMessaging(now=T0), FakeGateway(), now=[T0]
    )
    tools = _ScopedPersonalTools(
        deps=deps,
        owner_user_id="u-m1",
        org_powers={12: frozenset(org.powers)},
        org_names={12: "CESS"},
        org_contexts={12: org},
        now_utc=T0,
        tz_name="Asia/Shanghai",
    )

    val_upper = await tools.validate_proposal(
        12,
        [{"type": "cancel_scheduled_action", "scheduled_action_id": sid.upper()}],
    )
    assert val_upper.valid is True
    assert fake_core.validate_calls[-1][2][0]["expected_edit_rev"] == 7

    val_mreq = await tools.validate_proposal(
        12,
        [
            {
                "type": "submit_president_request",
                "reason": "Please schedule reminder",
                "requested_action": {
                    "type": "schedule_action",
                    "title": "Code Sprint reminder",
                    "trigger": {
                        "type": "relative_to_event",
                        "activity_id": 42,
                        "anchor": "activity_start",
                        "offset_minutes": -1440,
                    },
                    "action": {
                        "type": "post_group_notice",
                        "conversation_ids": [cid],
                        "text": "Starts tomorrow!",
                        "linked_activity_id": 42,
                    },
                },
            }
        ],
    )
    assert val_mreq.valid is True
    sent_mreq = fake_core.validate_calls[-1][2][0]["requested_action"]
    assert sent_mreq["trigger"]["expected_resolved_run_at"] == "2026-12-29T06:00:00Z"
    assert sent_mreq["action"]["expected_facts_version"] == FACTS_V1
    assert tools.last_validated_actions is not None
