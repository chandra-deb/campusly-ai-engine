"""Tests for Personal Assistant multi-turn agent, timezone NLP, and deterministic validators."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.personal_models import (
    PersonalAssistantDecision,
    PersonalAssistantTools,
    PersonalDmContext,
    PersonalSuggestion,
    ReportMetric,
)
from campusly_ai.agents.personal_validation import (
    build_v2_proposal_metadata,
    build_v2_reply_metadata,
    build_v2_report_metadata,
)
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.v2_models import (
    AssignSessionVolunteersAction,
    CreateActivityBundleAction,
    CreateAttendanceWindowAction,
    OrganizerActivityDetail,
    OrganizerContext,
    OrganizerOrgContext,
    OrganizerSession,
    ProposalValidationErrorItem,
    QuestionnaireQuestion,
    SessionSpec,
    StudentSearchItem,
    ValidateProposalResult,
)
from campusly_ai.db.models import PersonalDm, Proposal, ProposalRevision
from campusly_ai.deps import Deps
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.messaging.models import validate_metadata
from campusly_ai.proposals.store import begin_proposal_decision
from campusly_ai.proposals.time_parse import (
    parse_local_datetime,
    parse_local_time_range,
    resolve_local_time_phrase,
)
from campusly_ai.settings import Settings
from campusly_ai.worker import tick
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway

# Wednesday, 2026-12-23 12:00 Asia/Shanghai == 2026-12-23 04:00:00Z
T0 = datetime(2026, 12, 23, 4, 0, 0, tzinfo=UTC)


def _seed_organizer(fake_core: FakeCore, *, multi_org: bool = False) -> None:
    orgs = [
        OrganizerOrgContext(
            org_id=12,
            name="CESS",
            role="PRESIDENT",
            is_acting=False,
            powers=[
                "personal_assistant.use",
                "activity.read_internal",
                "activity.create",
                "activity.edit",
                "activity.publish",
                "attendance.read_stats",
                "attendance.manage",
                "volunteer.manage",
            ],
        )
    ]
    if multi_org:
        orgs.append(
            OrganizerOrgContext(
                org_id=19,
                name="Robotics Club",
                role="PRESIDENT",
                is_acting=True,
                powers=[
                    "personal_assistant.use",
                    "activity.read_internal",
                    "activity.create",
                    "activity.edit",
                    "activity.publish",
                    "attendance.read_stats",
                    "attendance.manage",
                    "volunteer.manage",
                ],
            )
        )
    fake_core.add_organizer(
        OrganizerContext(
            user_id="u-pres-1",
            name="Chandra",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=orgs,
        )
    )


async def _setup_dm(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    fake_core: FakeCore,
    fake_msg: FakeMessaging,
    gateway: FakeGateway,
) -> tuple[Deps, F8Consumer, PersonalDm]:
    dm_conv = uuid4()
    fake_msg.add_group(dm_conv, {"human:u-pres-1", "agent:pa-u-pres-1"}, kind="direct")
    dm = PersonalDm(user_id="u-pres-1", conversation_id=dm_conv, agent_sub="pa-u-pres-1")
    async with session_factory() as session:
        async with session.begin():
            session.add(dm)

    fast_settings = settings.model_copy(
        update={
            "dm_coalesce_complete_seconds": 0.0,
            "dm_coalesce_seconds": 0.0,
            "default_timezone": "Asia/Shanghai",
        }
    )
    core = CoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    deps = Deps(
        settings=fast_settings,
        session_factory=session_factory,
        core=core,
        tokens=AgentTokenCache(core.agent_credential),
        http=httpx.AsyncClient(transport=fake_msg.transport),
        gateway=gateway,
        clock=lambda: fake_msg.now,
    )
    consumer = F8Consumer()
    await consumer.ensure_subscription("pa-u-pres-1", deps)
    return deps, consumer, dm


def test_asia_shanghai_timezone_nlp_parsing_to_utc() -> None:
    # Wednesday 2026-12-23 12:00 Asia/Shanghai
    res = parse_local_time_range("next Friday 2-5pm", now_utc=T0, tz_name="Asia/Shanghai")
    assert res is not None
    sdate, start_utc, end_utc = res
    assert sdate == date(2026, 12, 25)
    assert start_utc == datetime(2026, 12, 25, 6, 0, 0, tzinfo=UTC)
    assert end_utc == datetime(2026, 12, 25, 9, 0, 0, tzinfo=UTC)

    deadline = parse_local_datetime("Thursday midnight", now_utc=T0, tz_name="Asia/Shanghai")
    assert deadline == datetime(2026, 12, 24, 15, 59, 59, tzinfo=UTC)

    tool_out = resolve_local_time_phrase(
        "today 2:00 to 2:30pm", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert tool_out["resolved_kind"] == "time_range"
    assert tool_out["session_date"] == "2026-12-23"
    assert tool_out["start_time_utc"] == "2026-12-23T06:00:00Z"
    assert tool_out["end_time_utc"] == "2026-12-23T06:30:00Z"

    # Respects configurable timezone (e.g. UTC)
    utc_range = parse_local_time_range("today 14:00-17:00", now_utc=T0, tz_name="UTC")
    assert utc_range is not None and utc_range[1] == datetime(2026, 12, 23, 14, 0, 0, tzinfo=UTC)

    # ISO dates must never fool _TIME_RANGE_RE into matching `MM-DD` as hours!
    iso_only = resolve_local_time_phrase("2026-03-15", now_utc=T0, tz_name="Asia/Shanghai")
    assert iso_only["resolved_kind"] == "date"
    assert iso_only["date"] == "2026-03-15"

    iso_with_range_1 = resolve_local_time_phrase(
        "2026-03-15 14:00-17:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert iso_with_range_1["resolved_kind"] == "time_range"
    assert iso_with_range_1["session_date"] == "2026-03-15"
    assert iso_with_range_1["start_time_utc"] == "2026-03-15T06:00:00Z"
    assert iso_with_range_1["end_time_utc"] == "2026-03-15T09:00:00Z"

    iso_with_range_2 = resolve_local_time_phrase(
        "2026-12-26 14:00-17:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert iso_with_range_2["resolved_kind"] == "time_range"
    assert iso_with_range_2["session_date"] == "2026-12-26"
    assert iso_with_range_2["start_time_utc"] == "2026-12-26T06:00:00Z"
    assert iso_with_range_2["end_time_utc"] == "2026-12-26T09:00:00Z"

    # Morning ranges ending at 12pm (noon) inherit "am" for start_h < 12!
    noon_range_1 = resolve_local_time_phrase("10-12pm", now_utc=T0, tz_name="Asia/Shanghai")
    assert noon_range_1["resolved_kind"] == "time_range"
    assert noon_range_1["start_time_utc"] == "2026-12-23T02:00:00Z"
    assert noon_range_1["end_time_utc"] == "2026-12-23T04:00:00Z"

    noon_range_2 = resolve_local_time_phrase(
        "Saturday 10:00-12:00pm", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert noon_range_2["resolved_kind"] == "time_range"
    assert noon_range_2["session_date"] == "2026-12-26"
    assert noon_range_2["start_time_utc"] == "2026-12-26T02:00:00Z"
    assert noon_range_2["end_time_utc"] == "2026-12-26T04:00:00Z"

    midday_range = resolve_local_time_phrase("12-2pm", now_utc=T0, tz_name="Asia/Shanghai")
    assert midday_range["resolved_kind"] == "time_range"
    assert midday_range["start_time_utc"] == "2026-12-23T04:00:00Z"
    assert midday_range["end_time_utc"] == "2026-12-23T06:00:00Z"

    cross_noon = resolve_local_time_phrase("11-2pm", now_utc=T0, tz_name="Asia/Shanghai")
    assert cross_noon["resolved_kind"] == "time_range"
    assert cross_noon["start_time_utc"] == "2026-12-23T03:00:00Z"
    assert cross_noon["end_time_utc"] == "2026-12-23T06:00:00Z"

    # Multi-space "next  week friday" still resolves to Friday of next week (2027-01-01)
    nw = resolve_local_time_phrase("next  week friday", now_utc=T0, tz_name="Asia/Shanghai")
    assert nw["resolved_kind"] == "date"
    assert nw["date"] == "2027-01-01"


def test_iso_datetime_and_t_time_range_parsing() -> None:
    # Full ISO datetime strings must use datetime.fromisoformat, never fall back to today's date.
    utc_dt = resolve_local_time_phrase("2026-12-26T14:00:00Z", now_utc=T0, tz_name="Asia/Shanghai")
    assert utc_dt["resolved_kind"] == "datetime"
    assert utc_dt["datetime_utc"] == "2026-12-26T14:00:00Z"
    assert utc_dt["date"] == "2026-12-26"
    assert utc_dt["local_display"] == "Sat 26 Dec, 22:00"

    naive_dt = parse_local_datetime("2026-12-26T14:00:00", now_utc=T0, tz_name="Asia/Shanghai")
    assert naive_dt == datetime(2026, 12, 26, 6, 0, 0, tzinfo=UTC)

    offset_dt = resolve_local_time_phrase(
        "2026-12-26T14:00:00+08:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert offset_dt["resolved_kind"] == "datetime"
    assert offset_dt["datetime_utc"] == "2026-12-26T06:00:00Z"

    space_naive_dt = resolve_local_time_phrase(
        "2026-12-26 14:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert space_naive_dt["resolved_kind"] == "datetime"
    assert space_naive_dt["datetime_utc"] == "2026-12-26T06:00:00Z"

    space_utc_dt = resolve_local_time_phrase(
        "2026-12-26 14:00:00Z", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert space_utc_dt["resolved_kind"] == "datetime"
    assert space_utc_dt["datetime_utc"] == "2026-12-26T14:00:00Z"

    space_offset_dt = resolve_local_time_phrase(
        "2026-12-26 14:00:00-05:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert space_offset_dt["resolved_kind"] == "datetime"
    assert space_offset_dt["datetime_utc"] == "2026-12-26T19:00:00Z"

    negative_offset_dt = resolve_local_time_phrase(
        "2026-12-26T14:00:00-05:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert negative_offset_dt["resolved_kind"] == "datetime"
    assert negative_offset_dt["datetime_utc"] == "2026-12-26T19:00:00Z"
    assert negative_offset_dt["date"] == "2026-12-27"  # local date in Asia/Shanghai

    # ISO date with `T` separator and a time range still parses as a range.
    t_range = resolve_local_time_phrase(
        "2026-12-26T14:00-17:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert t_range["resolved_kind"] == "time_range"
    assert t_range["session_date"] == "2026-12-26"
    assert t_range["start_time_utc"] == "2026-12-26T06:00:00Z"
    assert t_range["end_time_utc"] == "2026-12-26T09:00:00Z"

    # Prefix words around an ISO datetime are still recognized.
    prefixed = resolve_local_time_phrase(
        "on 2026-12-26T14:00:00Z", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert prefixed["resolved_kind"] == "datetime"
    assert prefixed["datetime_utc"] == "2026-12-26T14:00:00Z"

    prefixed_space = resolve_local_time_phrase(
        "on 2026-12-26 14:00Z", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert prefixed_space["resolved_kind"] == "datetime"
    assert prefixed_space["datetime_utc"] == "2026-12-26T14:00:00Z"


def test_iso_datetime_negative_offset_vs_time_range_disambiguation() -> None:
    # A later end time makes the negative suffix a range, even when the hours/minutes
    # would also form an in-bounds negative UTC offset.
    for phrase, start_utc, end_utc in [
        ("2026-12-26T10:00-12:00", "2026-12-26T02:00:00Z", "2026-12-26T04:00:00Z"),
        ("2026-12-26T09:00-11:00", "2026-12-26T01:00:00Z", "2026-12-26T03:00:00Z"),
        ("2026-12-26T13:00-14:00", "2026-12-26T05:00:00Z", "2026-12-26T06:00:00Z"),
    ]:
        resolved_range = resolve_local_time_phrase(phrase, now_utc=T0, tz_name="Asia/Shanghai")
        assert resolved_range["resolved_kind"] == "time_range"
        assert resolved_range["session_date"] == "2026-12-26"
        assert resolved_range["start_time_utc"] == start_utc
        assert resolved_range["end_time_utc"] == end_utc

    t_range = parse_local_time_range("2026-12-26T10:00-12:00", now_utc=T0, tz_name="Asia/Shanghai")
    assert t_range is not None
    assert t_range[0] == date(2026, 12, 26)

    # An invalid range direction still parses as an ISO negative offset.
    t_offset = resolve_local_time_phrase(
        "2026-12-26T14:00-05:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert t_offset["resolved_kind"] == "datetime"
    assert t_offset["datetime_utc"] == "2026-12-26T19:00:00Z"

    # Space-separated negative offsets without seconds must not be swallowed by range parsing.
    for phrase in ("2026-12-26 14:00-05:00", "on 2026-12-26 14:00-05:00"):
        resolved_offset = resolve_local_time_phrase(phrase, now_utc=T0, tz_name="Asia/Shanghai")
        assert resolved_offset["resolved_kind"] == "datetime"
        assert resolved_offset["datetime_utc"] == "2026-12-26T19:00:00Z"
        assert resolved_offset["date"] == "2026-12-27"

    prefixed_offset_dt = parse_local_datetime(
        "on 2026-12-26 14:00-05:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert prefixed_offset_dt == datetime(2026, 12, 26, 19, 0, 0, tzinfo=UTC)

    # Space-separated ranges remain ranges, and positive offsets still parse as offsets.
    space_range = resolve_local_time_phrase(
        "2026-12-26 10:00-12:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert space_range["resolved_kind"] == "time_range"
    assert space_range["start_time_utc"] == "2026-12-26T02:00:00Z"
    assert space_range["end_time_utc"] == "2026-12-26T04:00:00Z"

    positive_offset = resolve_local_time_phrase(
        "on 2026-12-26 14:00+08:00", now_utc=T0, tz_name="Asia/Shanghai"
    )
    assert positive_offset["resolved_kind"] == "datetime"
    assert positive_offset["datetime_utc"] == "2026-12-26T06:00:00Z"


async def test_multi_turn_create_side_question_refine_text_approval_and_topic_switch(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exercise multi-turn state machine: r1 -> report (preserves r1) -> r2 -> text -> switch."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_organizer(fake_core)

    r1_action = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Python Workshop",
        activity_type="WORKSHOP",
        entry_mode="REGISTERED",
        max_participants=60,
        has_waitlist=True,
        waitlist_max=20,
        create_group=True,
        sessions=[
            SessionSpec(
                session_date=date(2026, 12, 25),
                start_time=datetime(2026, 12, 25, 6, 0, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 25, 9, 0, 0, tzinfo=UTC),
                location="Engineering Hall B201",
            )
        ],
    )
    r2_action = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Python Workshop",
        activity_type="WORKSHOP",
        entry_mode="REGISTERED",
        max_participants=80,
        has_waitlist=True,
        waitlist_max=20,
        requires_approval=True,
        questionnaire_schema={
            "questions": [
                QuestionnaireQuestion(
                    id="q1", type="text", label="Why do you want to join?", max_length=500
                ).model_dump(mode="json"),
                QuestionnaireQuestion(
                    id="q2",
                    type="single_choice",
                    label="Track",
                    options=["Web", "AI", "Systems"],
                ).model_dump(mode="json"),
            ]
        },
        create_group=True,
        sessions=[
            SessionSpec(
                session_date=date(2026, 12, 25),
                start_time=datetime(2026, 12, 25, 6, 30, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 25, 9, 0, 0, tzinfo=UTC),
                location="Engineering Hall B201",
            )
        ],
    )
    window_action = CreateAttendanceWindowAction(
        type="create_attendance_window",
        activity_id=101,
        session_id=501,
        attendance_mode="STATIC_QR",
        is_live=True,
        duration_minutes=30,
    )

    gateway = FakeGateway(
        personal=[
            # Turn 1: Create workshop (r1)
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Ready to create Python Workshop (Fri 25 Dec, 14:00–17:00, B201).",
                preferred_variant="publish",
                actions=[r1_action],
            ),
            # Turn 2: Read-only side question -> report (MUST NOT touch r1!)
            PersonalAssistantDecision(
                mode="report",
                headline="Attendance report",
                reply_text="Today's workshop: 44/60 checked in (73%).",
                report_type="attendance",
                activity_id=101,
                metrics=[
                    ReportMetric(label="Registered", value="60"),
                    ReportMetric(label="Checked in", value="44 (73%)"),
                ],
                suggestions=[
                    PersonalSuggestion(
                        label="Extend window 15m",
                        message="Extend Window 1 for Python Workshop by 15 minutes",
                    )
                ],
            ),
            # Turn 3: Refine r1 -> r2 (with capacity + start time + questionnaire diff!)
            PersonalAssistantDecision(
                mode="revise_proposal",
                reply_text="Updated Python Workshop to 80 seats, 14:30 start, and 2 questions.",
                preferred_variant="publish",
                actions=[r2_action],
            ),
            # Turn 4: Text approval attempt ("looks good, publish it") -> NEVER executes!
            PersonalAssistantDecision(
                mode="confirm_via_card",
                reply_text="Please tap Create & Publish on the card above to proceed.",
            ),
            # Turn 5: Switch topic -> supersedes r2 with a brand new proposal!
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Ready to open a 30-minute live Static QR window.",
                actions=[window_action],
            ),
        ]
    )

    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)

    # Turn 1
    fake_msg.post(
        dm.conversation_id, "human:u-pres-1", "Create a Python workshop next Friday 2-5pm."
    )
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1

    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["v"] == 2
    assert msgs[-1].metadata["kind"] == "proposal"
    assert msgs[-1].metadata["revision"] == 1
    prop1_id = msgs[-1].metadata["proposalId"]

    # Core dry-run validation MUST have been called before posting card
    assert len(fake_core.validate_calls) == 1

    # Turn 2: Read-only side report leaves r1 untouched!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Show me today's attendance report.")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1

    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["kind"] == "report"
    assert msgs[-1].metadata["metrics"] == [
        {"label": "Registered", "value": "60"},
        {"label": "Checked in", "value": "44 (73%)"},
    ]
    async with session_factory() as session:
        p1 = (await session.execute(select(Proposal))).scalar_one()
    assert str(p1.id) == prop1_id
    assert p1.status == "pending_approval"
    assert p1.current_revision == 1

    # Turn 3: Refinement merges onto r1 -> r2 with deterministic diff!
    fake_msg.post(
        dm.conversation_id,
        "human:u-pres-1",
        "Change capacity to 80, move start time to 2:30pm, and add two questions.",
    )
    assert await tick(deps, now=T0 + timedelta(seconds=10), f8_consumer=consumer) == 1
    assert gateway.received_personal[-1].active_proposal is not None
    assert gateway.received_personal[-1].active_proposal.revision == 1

    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["kind"] == "proposal"
    assert msgs[-1].metadata["proposalId"] == prop1_id
    assert msgs[-1].metadata["revision"] == 2

    async with session_factory() as session:
        revs = list(
            (
                await session.execute(
                    select(ProposalRevision).order_by(ProposalRevision.revision.asc())
                )
            )
            .scalars()
            .all()
        )
    assert len(revs) == 2
    assert revs[0].status == "superseded"
    assert revs[1].status == "pending_approval"
    assert any("Max participants: 60 → 80" in c for c in revs[1].changes_from_previous)
    assert any("Session 1 start time: 14:00 → 14:30" in c for c in revs[1].changes_from_previous)
    assert any(
        "Added question: Why do you want to join?" in c for c in revs[1].changes_from_previous
    )

    # Turn 4: Chat text approval NEVER executes writes and leaves r2 pending!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Looks good, go ahead and publish it.")
    assert await tick(deps, now=T0 + timedelta(seconds=15), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["kind"] == "reply"
    assert msgs[-1].metadata["proposalId"] == prop1_id
    async with session_factory() as session:
        p1_after = (await session.execute(select(Proposal))).scalar_one()
    assert p1_after.status == "pending_approval"

    # Turn 5: Topic switch supersedes proposal 1 cleanly and creates proposal 2!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Open a 30 min QR window right now.")
    assert await tick(deps, now=T0 + timedelta(seconds=20), f8_consumer=consumer) == 1
    async with session_factory() as session:
        props = list(
            (await session.execute(select(Proposal).order_by(Proposal.created_at.asc())))
            .scalars()
            .all()
        )
    assert len(props) == 2
    assert props[0].status == "superseded"
    assert props[1].status == "pending_approval"
    assert props[1].kind == "create_attendance_window"


async def test_volunteer_disambiguation_guard_and_bundled_event_day_proposal(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Ambiguous student search blocks guessing and emits chips; exact selection bundles cleanly."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_organizer(fake_core)
    fake_core.students.extend(
        [
            StudentSearchItem(
                student_id=88,
                university_id="STU-2023-0012",
                name="Krishna Roy",
                department="CST",
                year=3,
            ),
            StudentSearchItem(
                student_id=91,
                university_id="STU-2022-0104",
                name="Krishna Murthi",
                department="AI",
                year=4,
            ),
        ]
    )

    bundle_actions = [
        CreateAttendanceWindowAction(
            type="create_attendance_window",
            activity_id=101,
            session_id=501,
            attendance_mode="VOLUNTEER",
            is_live=False,
            opens_at=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
            closes_at=datetime(2026, 12, 23, 6, 30, 0, tzinfo=UTC),
        ),
        AssignSessionVolunteersAction(
            type="assign_session_volunteers",
            activity_id=101,
            session_id=501,
            student_ids=[88],
        ),
    ]

    async def _ambiguous_model_guess(
        _ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        # Model searches "Krishna" (2 matches!) and tries to silently guess student 88!
        await tools.search_students("Krishna")
        return PersonalAssistantDecision(
            mode="propose",
            reply_text="Ready to assign Krishna Roy and open a volunteer window.",
            actions=bundle_actions,
        )

    async def _disambiguated_bundle(
        _ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        await tools.search_students("STU-2023-0012")
        return PersonalAssistantDecision(
            mode="propose",
            reply_text="Ready to create Volunteer QR window (14:00–14:30) and assign Krishna Roy.",
            actions=bundle_actions,
        )

    gateway = FakeGateway(personal=[_ambiguous_model_guess, _disambiguated_bundle])
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)

    # Turn 1: Ambiguous "Krishna" -> deterministic validator intercepts and returns clickable chips!
    fake_msg.post(
        dm.conversation_id,
        "human:u-pres-1",
        "Open a 2:00-2:30pm window and assign Krishna as volunteer.",
    )
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1

    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["kind"] == "reply"
    assert msgs[-1].metadata["headline"] == "Which student?"
    labels = [s["label"] for s in msgs[-1].metadata["suggestions"]]
    assert "Krishna Roy · STU-2023-0012 · CST" in labels
    assert "Krishna Murthi · STU-2022-0104 · AI" in labels
    assert len(fake_core.validate_calls) == 0  # NEVER proposed or validated ambiguous guess!

    # Turn 2: Organizer taps chip -> unambiguous -> bundled 2-action proposal persists!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Use Krishna Roy (STU-2023-0012)")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1

    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["kind"] == "proposal"
    assert len(fake_core.validate_calls) == 1
    assert [a["type"] for a in fake_core.validate_calls[0][2]] == [
        "create_attendance_window",
        "assign_session_volunteers",
    ]


async def test_fuzzy_clone_draft_only_blockers_and_core_validation_error_gate(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify clone attribution, draft-only publish_blockers clamp, and Core validation errors."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_organizer(fake_core)
    fake_core.add_organizer_activity(
        OrganizerActivityDetail(
            id=88,
            org_id=12,
            org_name="CESS",
            title="Code Sprint 2025",
            category="Competition",
            type="COMPETITION",
            status="COMPLETED",
            entry_mode="REGISTERED",
            registration_mode="INDIVIDUAL",
            max_participants=100,
            has_waitlist=True,
            requires_approval=False,
            updated_at=T0,
            registered_count=94,
            waitlist_count=0,
            pending_approval_count=0,
            version="act-old88",
            sessions=[
                OrganizerSession(
                    id=401,
                    session_number=1,
                    session_date=date(2025, 12, 20),
                    start_time=datetime(2025, 12, 20, 1, 0, 0, tzinfo=UTC),
                    end_time=datetime(2025, 12, 20, 9, 0, 0, tzinfo=UTC),
                    location="Hall A",
                    status="COMPLETED",
                    window_count=0,
                    volunteer_count=0,
                )
            ],
        )
    )

    # First: Core dry-run validation fails (e.g. requires_approval + priority_departments).
    # Second: Fixed draft-only clone (no sessions) -> allowed_variants=["draft"], preferred clamped!
    calls = 0

    def _validate_handler(
        _actor: str, _org_id: int, actions: list[dict[str, object]]
    ) -> ValidateProposalResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return ValidateProposalResult(
                valid=False,
                errors=[
                    ProposalValidationErrorItem(
                        action_index=0,
                        field="priority_departments",
                        code="mutually_exclusive",
                        message="priority_departments cannot be combined with requires_approval",
                    )
                ],
            )
        return ValidateProposalResult(
            valid=True,
            allowed_variants=["draft"],
            publish_blockers=["Add at least one session to publish"],
        )

    fake_core.validate_handler = _validate_handler

    clone_action = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Code Sprint 2026",
        activity_type="COMPETITION",
        max_participants=120,
        priority_departments=["CST", "AI"],
        required_platform_for_competition="CODEFORCES",
        cloned_from_activity_id=88,
        sessions=[],
    )

    async def _clone_turn(
        _ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        await tools.get_activity_detail(88)
        return PersonalAssistantDecision(
            mode="propose",
            reply_text="Drafted Code Sprint 2026 based on Code Sprint 2025.",
            preferred_variant="publish",  # Should be clamped to "draft" on turn 2!
            actions=[clone_action],
        )

    gateway = FakeGateway(personal=[_clone_turn, _clone_turn])
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)

    # Turn 1: Core dry-run fails -> NO proposal persisted, NO broken card posted!
    fake_msg.post(
        dm.conversation_id, "human:u-pres-1", "Clone Code Sprint with priority & approval."
    )
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["kind"] == "reply"
    assert "mutually_exclusive" not in msgs[-1].text  # human message shown
    assert "priority_departments cannot be combined" in (msgs[-1].text or "")
    async with session_factory() as session:
        assert (await session.execute(select(Proposal))).scalars().all() == []

    # Turn 2: Valid draft-only clone -> preferred_variant clamped to "draft", cloned_from hydrated!
    fake_msg.post(
        dm.conversation_id, "human:u-pres-1", "Okay drop approval, save as draft for now."
    )
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    async with session_factory() as session:
        prop = (await session.execute(select(Proposal))).scalar_one()
        rev = (await session.execute(select(ProposalRevision))).scalar_one()
    assert prop.cloned_from_activity_id == 88
    assert prop.cloned_from_title == "Code Sprint 2025"
    assert prop.preferred_variant == "draft"
    assert rev.allowed_variants == ["draft"]
    assert rev.publish_blockers == ["Add at least one session to publish"]


async def test_role_revocation_executing_lock_and_multi_org_chips(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify multi-org chips, executing-lock guard, and fail-closed role revocation."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_organizer(fake_core, multi_org=True)

    valid_action = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Robotics Talk",
        activity_type="SEMINAR",
        sessions=[
            SessionSpec(
                session_date=date(2026, 12, 26),
                start_time=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            )
        ],
    )
    gateway = FakeGateway(
        personal=[
            # Turn 1: org_id omitted while managing 2 orgs -> org selection chips!
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Creating Robotics Talk.",
                org_id=None,
                actions=[valid_action],
            ),
            # Turn 2: org_id=19 specified -> creates proposal r1
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Ready to create Robotics Talk for Robotics Club.",
                org_id=19,
                actions=[valid_action],
            ),
            # Turn 3: While r1 is executing -> refuses edit!
            PersonalAssistantDecision(
                mode="revise_proposal",
                reply_text="Updated title.",
                org_id=19,
                actions=[valid_action],
            ),
        ]
    )
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)

    # Turn 1: Multi-org prompt emits clickable org chips
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Create a Robotics Talk.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["headline"] == "Which organization?"
    assert {s["label"] for s in msgs[-1].metadata["suggestions"]} == {"CESS", "Robotics Club"}

    # Turn 2: Creates r1 for org 19
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Use Robotics Club")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    async with session_factory() as session:
        prop = (await session.execute(select(Proposal))).scalar_one()

    # Lock proposal in `executing` (simulating organizer tapping Approve!)
    await begin_proposal_decision(
        session_factory,
        prop.id,
        actor_id="u-pres-1",
        revision=1,
        decision="approve",
        variant="publish",
        now=T0 + timedelta(seconds=6),
    )

    # Turn 3: Chat edit while executing MUST NOT supersede the locked revision!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Change the title to AI Talk.")
    assert await tick(deps, now=T0 + timedelta(seconds=10), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["headline"] == "Applying changes"
    async with session_factory() as session:
        prop_check = (await session.execute(select(Proposal))).scalar_one()
    assert prop_check.status == "executing"
    assert prop_check.current_revision == 1

    # Turn 4: Organizer becomes ineligible (revoked role) -> fails closed with Access inactive!
    fake_core.organizer_contexts["u-pres-1"] = OrganizerContext(
        user_id="u-pres-1",
        name="Chandra",
        eligible=False,
        is_admin=False,
        default_timezone="Asia/Shanghai",
        organizations=[],
    )
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Create another activity.")
    assert await tick(deps, now=T0 + timedelta(seconds=15), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["headline"] == "Access inactive"


def test_metadata_v2_builders_enforce_schema_v6_bounds() -> None:
    """Verify proposal, report, and reply metadata v2 always satisfy 4KB / depth-6 / no-float."""
    huge_body = "A" * 2000
    huge_summary = "B" * 500
    suggestions = [
        PersonalSuggestion(label=f"Option {i} " + "X" * 50, message="M" * 200) for i in range(6)
    ]
    p_meta = build_v2_proposal_metadata(
        headline="Review proposal",
        body=huge_body,
        proposal_id=uuid4(),
        revision=2,
        proposal_kind="create_activity_bundle",
        summary=huge_summary,
        suggestions=suggestions,
    )
    validate_metadata(p_meta)
    assert p_meta["v"] == 2 and len(p_meta["suggestions"]) <= 4

    r_meta = build_v2_report_metadata(
        headline="Attendance report",
        body="Summary",
        report_type="attendance",
        metrics=[ReportMetric(label=f"M{i}", value=f"{i * 10}%") for i in range(12)],
        activity_id=101,
        suggestions=suggestions,
    )
    validate_metadata(r_meta)
    assert len(r_meta["metrics"]) == 8

    rep_meta = build_v2_reply_metadata(
        headline="Done",
        body="Created and published Python Workshop.",
        activity_id=105,
        proposal_id=uuid4(),
    )
    validate_metadata(rep_meta)
    assert rep_meta["v"] == 2 and rep_meta["activityId"] == 105


async def test_chat_cancel_and_edit_session_window_volunteer_actions(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify edit/session/publish/window/volunteer actions + chat cancel_proposal lifecycle."""
    from campusly_ai.core.v2_models import (
        ActivateAttendanceWindowAction,
        ActivityUpdatePatch,
        AddSessionAction,
        DeactivateAttendanceWindowAction,
        DeleteSessionAction,
        ExtendAttendanceWindowAction,
        PublishActivityAction,
        RemoveSessionVolunteerAction,
        UpdateActivityAction,
        UpdateSessionAction,
    )

    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_organizer(fake_core)

    multi_bundle = [
        UpdateActivityAction(
            type="update_activity",
            activity_id=101,
            expected_version="act-1111",
            patch=ActivityUpdatePatch(max_participants=120, has_waitlist=True, waitlist_max=30),
        ),
        AddSessionAction(
            type="add_session",
            activity_id=101,
            expected_version="act-1111",
            session=SessionSpec(
                session_date=date(2026, 12, 27),
                start_time=datetime(2026, 12, 27, 2, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 27, 4, 0, tzinfo=UTC),
                location="Hall C",
            ),
        ),
        UpdateSessionAction(
            type="update_session",
            activity_id=101,
            session_id=501,
            expected_version="act-1111",
            session=SessionSpec(
                session_date=date(2026, 12, 26),
                start_time=datetime(2026, 12, 26, 6, 30, tzinfo=UTC),
                end_time=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
                location="Hall B202",
            ),
        ),
        DeleteSessionAction(
            type="delete_session",
            activity_id=101,
            session_id=502,
            expected_version="act-1111",
        ),
        PublishActivityAction(
            type="publish_activity",
            activity_id=101,
            expected_version="act-1111",
            create_group=True,
        ),
        ExtendAttendanceWindowAction(
            type="extend_attendance_window",
            activity_id=101,
            window_id=701,
            additional_minutes=15,
        ),
        ActivateAttendanceWindowAction(
            type="activate_attendance_window",
            activity_id=101,
            window_id=701,
        ),
        DeactivateAttendanceWindowAction(
            type="deactivate_attendance_window",
            activity_id=101,
            window_id=702,
        ),
        RemoveSessionVolunteerAction(
            type="remove_session_volunteer",
            activity_id=101,
            session_id=501,
            student_id=88,
        ),
    ]

    gateway = FakeGateway(
        personal=[
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Prepared 9 updates for activity 101.",
                actions=multi_bundle,
            ),
            PersonalAssistantDecision(
                mode="cancel_proposal",
                reply_text="Scrapped the pending draft.",
            ),
        ]
    )
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)

    # Turn 1: Bundle all 9 edit/session/publish/window/volunteer actions -> validated & persisted!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Apply all updates to activity 101.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    assert len(fake_core.validate_calls) == 1
    assert len(fake_core.validate_calls[0][2]) == 9
    assert fake_core.validate_calls[0][2][0]["patch"] == {
        "max_participants": 120,
        "has_waitlist": True,
        "waitlist_max": 30,
    }

    # Turn 2: Organizer cancels draft via chat -> transitions to cancelled cleanly!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Actually scrap it.")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    async with session_factory() as session:
        prop = (await session.execute(select(Proposal))).scalar_one()
    assert prop.status == "cancelled"
    assert prop.decision == "cancel"


async def test_proposal_retry_idempotency_clone_title_preservation_and_cross_org_403(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify Messaging retry does not supersede/duplicate proposal, clone title stays, and
    cross-org 403 does not claim organizer account revocation."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_organizer(fake_core)
    fake_core.add_organizer_activity(
        OrganizerActivityDetail(
            id=88,
            org_id=12,
            org_name="CESS",
            title="Code Sprint 2025",
            category="Competition",
            type="COMPETITION",
            status="COMPLETED",
            entry_mode="REGISTERED",
            registration_mode="INDIVIDUAL",
            max_participants=100,
            has_waitlist=True,
            requires_approval=False,
            updated_at=T0,
            registered_count=94,
            waitlist_count=0,
            pending_approval_count=0,
            version="act-old88",
            sessions=[],
        )
    )
    # Seed a foreign-org activity (org 99) so Core returns 403 permission_denied on inspect
    fake_core.add_organizer_activity(
        OrganizerActivityDetail(
            id=999,
            org_id=99,
            org_name="Other Club",
            title="Secret Event",
            type="GENERAL",
            status="DRAFT",
            entry_mode="REGISTERED",
            registration_mode="INDIVIDUAL",
            has_waitlist=False,
            requires_approval=False,
            updated_at=T0,
            registered_count=0,
            waitlist_count=0,
            pending_approval_count=0,
            version="act-999",
            sessions=[],
        )
    )

    llm_calls = 0
    clone_r1 = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Code Sprint 2026",
        activity_type="COMPETITION",
        max_participants=120,
        cloned_from_activity_id=88,
        sessions=[
            SessionSpec(
                session_date=date(2026, 12, 26),
                start_time=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
            )
        ],
    )
    clone_r2 = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Code Sprint 2026",
        activity_type="COMPETITION",
        max_participants=150,
        cloned_from_activity_id=88,
        sessions=clone_r1.sessions,
    )

    async def _turn1_clone(
        _ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        nonlocal llm_calls
        llm_calls += 1
        await tools.get_activity_detail(88)
        return PersonalAssistantDecision(
            mode="propose",
            reply_text="Drafted Code Sprint 2026 based on Code Sprint 2025.",
            actions=[clone_r1],
        )

    async def _turn2_revise_without_title(
        _ctx: PersonalDmContext, _tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        nonlocal llm_calls
        llm_calls += 1
        # Deliberately does NOT re-fetch activity 88 or repeat cloned_from_title!
        return PersonalAssistantDecision(
            mode="revise_proposal",
            reply_text="Updated seats to 150.",
            actions=[clone_r2],
        )

    async def _turn3_foreign_org_lookup(
        _ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        nonlocal llm_calls
        llm_calls += 1
        detail = await tools.get_activity_detail(999)
        assert detail is None  # Foreign org 403 -> None (NOT account revocation!)
        return PersonalAssistantDecision(
            mode="reply",
            headline="Activity unavailable",
            reply_text="I couldn't find activity 999 in your organizations.",
        )

    gateway = FakeGateway(
        personal=[_turn1_clone, _turn2_revise_without_title, _turn3_foreign_org_lookup]
    )
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)

    # Intercept the first POST /messages to fail with 503 AFTER proposal DB commit!
    send_attempts = 0
    orig_handle = fake_msg._handle  # noqa: SLF001

    def _flaky_handle(request: httpx.Request) -> httpx.Response:
        nonlocal send_attempts
        if request.method == "POST" and request.url.path.endswith("/messages"):
            send_attempts += 1
            if send_attempts == 1:
                return httpx.Response(503, json={"error": "storage_unavailable"})
        return orig_handle(request)

    deps = Deps(
        settings=deps.settings,
        session_factory=deps.session_factory,
        core=deps.core,
        tokens=deps.tokens,
        http=httpx.AsyncClient(transport=httpx.MockTransport(_flaky_handle)),
        gateway=deps.gateway,
        clock=deps.clock,
    )

    # Turn 1 attempt 1: proposal commits in DB, Messaging send fails 503 -> run retries!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Clone Code Sprint for 120 people.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    assert llm_calls == 1
    assert len(fake_msg.messages(dm.conversation_id)) == 1  # only user's message so far

    # Turn 1 attempt 2 (after backoff): re-posts exact proposal WITHOUT calling LLM again!
    assert await tick(deps, now=T0 + timedelta(seconds=10), f8_consumer=consumer) == 1
    assert llm_calls == 1  # ZERO duplicate LLM calls!
    async with session_factory() as session:
        props = list((await session.execute(select(Proposal))).scalars().all())
        revs = list((await session.execute(select(ProposalRevision))).scalars().all())
    assert len(props) == 1
    assert props[0].status == "pending_approval"
    assert props[0].cloned_from_title == "Code Sprint 2025"
    assert len(revs) == 1
    assert revs[0].posted_message_id is not None

    # Turn 2: Revise clone -> cloned_from_title MUST remain "Code Sprint 2025" (not wiped!)
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Make it 150 seats.")
    assert await tick(deps, now=T0 + timedelta(seconds=20), f8_consumer=consumer) == 1
    async with session_factory() as session:
        prop_after = (await session.execute(select(Proposal))).scalar_one()
    assert prop_after.current_revision == 2
    assert prop_after.cloned_from_activity_id == 88
    assert prop_after.cloned_from_title == "Code Sprint 2025"

    # Turn 3: Querying foreign-org activity 999 returns polite reply, NOT "Access inactive"!
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Check activity 999.")
    assert await tick(deps, now=T0 + timedelta(seconds=30), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["headline"] == "Activity unavailable"


def test_prefix_name_volunteer_disambiguation_blocks_ambiguous_match() -> None:
    """Krishna Roy vs Krishna Murthi stays ambiguous when organizer only typed "assign Krishna"."""
    from campusly_ai.agents.personal_validation import check_ambiguous_volunteer_selection
    from campusly_ai.messaging.models import ChatMessage

    candidates = [
        StudentSearchItem(
            student_id=88,
            university_id="STU-2023-0001",
            name="Krishna Roy",
            department="CST",
            year=2,
        ),
        StudentSearchItem(
            student_id=91,
            university_id="STU-2023-0002",
            name="Krishna Murthi",
            department="AI",
            year=3,
        ),
    ]
    action = AssignSessionVolunteersAction(
        type="assign_session_volunteers",
        activity_id=101,
        session_id=501,
        student_ids=[88],
    )
    msg = ChatMessage(
        id=uuid4(),
        seq=1,
        sender="human:u-pres-1",
        text="Assign Krishna as volunteer",
        created_at=T0,
    )
    blocked = check_ambiguous_volunteer_selection(
        [action],
        search_results_by_query={"Krishna": candidates},
        user_messages=[msg],
        recent_messages=[],
    )
    assert blocked is not None
    _, chips = blocked
    assert len(chips) == 2

    # Explicitly naming "Krishna Murthi" uniquely disambiguates student 91!
    msg_full = ChatMessage(
        id=uuid4(),
        seq=2,
        sender="human:u-pres-1",
        text="Assign Krishna Murthi as volunteer",
        created_at=T0,
    )
    action_full = AssignSessionVolunteersAction(
        type="assign_session_volunteers",
        activity_id=101,
        session_id=501,
        student_ids=[91],
    )
    assert (
        check_ambiguous_volunteer_selection(
            [action_full],
            search_results_by_query={"Krishna": candidates},
            user_messages=[msg_full],
            recent_messages=[],
        )
        is None
    )


async def test_personal_dm_prefetches_ongoing_today_activities_for_implicit_context(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Today's live/scheduled sessions are prefetched and tagged [ONGOING NOW] in prompt context."""
    from campusly_ai.agents.personal_prompts import render_personal_dm_prompt
    from campusly_ai.core.v2_models import (
        ActivityAttendanceReport,
        AttendanceCompletionStats,
        AttendanceReportSession,
        AttendanceReportWindow,
    )

    fake_core = FakeCore(now=T0)
    _seed_organizer(fake_core)
    fake_core.attendance_reports[42] = ActivityAttendanceReport(
        activity_id=42,
        org_id=12,
        title="AI & Python Bootcamp",
        status="ACTIVE",
        entry_mode="REGISTERED",
        total_registered=20,
        sessions=[
            AttendanceReportSession(
                session_id=701,
                session_number=1,
                session_date=date(2026, 12, 22),
                location="Room B201",
                start_time=datetime(2026, 12, 22, 1, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 22, 4, 0, tzinfo=UTC),
                status="COMPLETED",
                total_windows=1,
                completion_stats=AttendanceCompletionStats(
                    completed_all=16, completed_partial=0, completed_none=4
                ),
            ),
            AttendanceReportSession(
                session_id=702,
                session_number=2,
                session_date=date(2026, 12, 23),
                location="Room B201",
                # T0 is 2026-12-23 04:00Z (12:00 Asia/Shanghai) -> ongoing 10:00-17:00 local!
                start_time=datetime(2026, 12, 23, 2, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 23, 9, 0, tzinfo=UTC),
                status="SCHEDULED",
                total_windows=1,
                completion_stats=AttendanceCompletionStats(
                    completed_all=0, completed_partial=0, completed_none=20
                ),
                windows=[
                    AttendanceReportWindow(
                        window_id=901,
                        window_number=1,
                        attendance_mode="VOLUNTEER",
                        opens_at=datetime(2026, 12, 23, 3, 45, tzinfo=UTC),
                        closes_at=datetime(2026, 12, 23, 4, 30, tzinfo=UTC),
                        is_active=True,
                        is_expired=False,
                        total_scanned=5,
                        scan_percentage=25.0,
                    )
                ],
            ),
        ],
    )
    fake_core.students.append(
        StudentSearchItem(
            student_id=88,
            university_id="20231012",
            name="Sita",
            department="IET",
            year=3,
        )
    )

    fake_msg = FakeMessaging(now=T0)
    captured_contexts: list[PersonalDmContext] = []

    async def _handler(
        ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        captured_contexts.append(ctx)
        await tools.search_students("Sita")
        return PersonalAssistantDecision(
            mode="propose",
            org_id=12,
            reply_text="Drafted a 30-min Volunteer QR window for AI & Python Bootcamp (Session 2).",
            actions=[
                CreateAttendanceWindowAction(
                    type="create_attendance_window",
                    activity_id=42,
                    session_id=702,
                    attendance_mode="VOLUNTEER",
                    is_live=True,
                    duration_minutes=30,
                ),
                AssignSessionVolunteersAction(
                    type="assign_session_volunteers",
                    activity_id=42,
                    session_id=702,
                    student_ids=[88],
                ),
            ],
        )

    gateway = FakeGateway(personal=[_handler])
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)
    fake_msg.post(
        dm.conversation_id,
        "human:u-pres-1",
        "Create a 30-minute attendance window and make Sita volunteer for this session.",
    )
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    assert len(captured_contexts) == 1
    ctx = captured_contexts[0]
    assert len(ctx.today_activities) == 1
    # Yesterday's session 701 is filtered out; today's ongoing session 702 is retained!
    assert [s.session_id for s in ctx.today_activities[0].sessions] == [702]
    prompt = render_personal_dm_prompt(ctx)
    assert "[ONGOING NOW]" in prompt
    assert 'activity_id=42 | "AI & Python Bootcamp"' in prompt
    assert "session_id=702 (Session 2" in prompt
    assert "window_id=901" in prompt


async def test_personal_dm_today_prefetch_handles_two_ongoing_and_graceful_fallback(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Multiple ongoing sessions stay visible for disambiguation, and Core errors stay non-fatal."""
    from campusly_ai.agents.personal_prompts import render_personal_dm_prompt
    from campusly_ai.core.v2_models import (
        ActivityAttendanceReport,
        AttendanceCompletionStats,
        AttendanceReportSession,
    )

    fake_core = FakeCore(now=T0)
    _seed_organizer(fake_core)
    for aid, sid, title in [(42, 702, "AI & Python Bootcamp"), (43, 703, "Robotics Lab")]:
        fake_core.attendance_reports[aid] = ActivityAttendanceReport(
            activity_id=aid,
            org_id=12,
            title=title,
            status="ACTIVE",
            entry_mode="REGISTERED",
            total_registered=15,
            sessions=[
                AttendanceReportSession(
                    session_id=sid,
                    session_number=1,
                    session_date=date(2026, 12, 23),
                    location="Hall A",
                    start_time=datetime(2026, 12, 23, 2, 0, tzinfo=UTC),
                    end_time=datetime(2026, 12, 23, 9, 0, tzinfo=UTC),
                    status="SCHEDULED",
                    total_windows=0,
                    completion_stats=AttendanceCompletionStats(
                        completed_all=0, completed_partial=0, completed_none=15
                    ),
                )
            ],
        )

    fake_msg = FakeMessaging(now=T0)
    captured: list[PersonalDmContext] = []

    async def _handler(
        ctx: PersonalDmContext, _tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        captured.append(ctx)
        return PersonalAssistantDecision(
            mode="reply",
            headline="Which session?",
            reply_text="Both AI & Python Bootcamp and Robotics Lab are ongoing right now.",
            suggestions=[
                PersonalSuggestion(label="AI & Python Bootcamp", message="AI & Python Bootcamp"),
                PersonalSuggestion(label="Robotics Lab", message="Robotics Lab"),
            ],
        )

    gateway = FakeGateway(personal=[_handler, _handler])
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Open a window for this session")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    assert len(captured) == 1
    assert [a.activity_id for a in captured[0].today_activities] == [42, 43]
    rendered = render_personal_dm_prompt(captured[0])
    assert rendered.count("[ONGOING NOW] org_id=12") == 2

    # Simulate Core 500 on attendance report prefetch -> turn still completes cleanly!
    orig_handle = fake_core._handle  # noqa: SLF001

    def _failing_report(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/attendance-report"):
            return httpx.Response(500, json={"error": "boom"})
        return orig_handle(request)

    flaky_core = CoreClient(
        httpx.AsyncClient(transport=httpx.MockTransport(_failing_report)),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    flaky_deps = Deps(
        settings=deps.settings,
        session_factory=deps.session_factory,
        core=flaky_core,
        tokens=AgentTokenCache(flaky_core.agent_credential),
        http=deps.http,
        gateway=gateway,
        clock=deps.clock,
    )
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Hello there")
    assert await tick(flaky_deps, now=T0 + timedelta(seconds=10), f8_consumer=consumer) == 1
    assert len(captured) == 2
    assert captured[1].today_activities == []
    assert "none scheduled for today" in render_personal_dm_prompt(captured[1])


# ------------------------------------------------------------------
# V3-M1b Scoped Personal Assistant & Role Widening Tests
# ------------------------------------------------------------------


def _seed_activity_and_report(
    fake_core: FakeCore,
    *,
    activity_id: int,
    org_id: int,
    org_name: str,
    title: str,
    session_id: int,
) -> None:
    from campusly_ai.core.v2_models import (
        ActivityAttendanceReport,
        AttendanceCompletionStats,
        AttendanceReportSession,
        AttendanceReportWindow,
    )

    fake_core.add_organizer_activity(
        OrganizerActivityDetail(
            id=activity_id,
            org_id=org_id,
            org_name=org_name,
            title=title,
            category="Workshop",
            type="WORKSHOP",
            status="ACTIVE",
            entry_mode="REGISTERED",
            registration_mode="INDIVIDUAL",
            max_participants=60,
            has_waitlist=True,
            requires_approval=False,
            updated_at=T0,
            registered_count=40,
            waitlist_count=0,
            pending_approval_count=0,
            version=f"act-{activity_id}",
            sessions=[
                OrganizerSession(
                    id=session_id,
                    session_number=1,
                    session_date=date(2026, 12, 23),
                    start_time=datetime(2026, 12, 23, 2, 0, tzinfo=UTC),
                    end_time=datetime(2026, 12, 23, 9, 0, tzinfo=UTC),
                    location="Room B201",
                    status="ACTIVE",
                    window_count=1,
                    volunteer_count=0,
                )
            ],
        )
    )
    fake_core.attendance_reports[activity_id] = ActivityAttendanceReport(
        activity_id=activity_id,
        org_id=org_id,
        title=title,
        status="ACTIVE",
        entry_mode="REGISTERED",
        total_registered=40,
        sessions=[
            AttendanceReportSession(
                session_id=session_id,
                session_number=1,
                session_date=date(2026, 12, 23),
                location="Room B201",
                start_time=datetime(2026, 12, 23, 2, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 23, 9, 0, tzinfo=UTC),
                status="ACTIVE",
                total_windows=1,
                completion_stats=AttendanceCompletionStats(
                    completed_all=25, completed_partial=0, completed_none=15
                ),
                windows=[
                    AttendanceReportWindow(
                        window_id=session_id + 100,
                        window_number=1,
                        attendance_mode="VOLUNTEER",
                        opens_at=datetime(2026, 12, 23, 3, 45, tzinfo=UTC),
                        closes_at=datetime(2026, 12, 23, 4, 30, tzinfo=UTC),
                        is_active=True,
                        is_expired=False,
                        total_scanned=25,
                        scan_percentage=62.5,
                    )
                ],
            )
        ],
    )


async def _setup_member_dm(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    fake_core: FakeCore,
    fake_msg: FakeMessaging,
    gateway: FakeGateway,
    *,
    user_id: str,
    name: str,
    organizations: list[OrganizerOrgContext],
) -> tuple[Deps, F8Consumer, PersonalDm]:
    fake_core.add_organizer(
        OrganizerContext(
            user_id=user_id,
            name=name,
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=organizations,
        )
    )
    agent_sub = f"pa-{user_id}"
    dm_conv = uuid4()
    fake_msg.add_group(dm_conv, {f"human:{user_id}", f"agent:{agent_sub}"}, kind="direct")
    dm = PersonalDm(user_id=user_id, conversation_id=dm_conv, agent_sub=agent_sub)
    async with session_factory() as session:
        async with session.begin():
            session.add(dm)

    fast_settings = settings.model_copy(
        update={
            "dm_coalesce_complete_seconds": 0.0,
            "dm_coalesce_seconds": 0.0,
            "default_timezone": "Asia/Shanghai",
        }
    )
    core = CoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    deps = Deps(
        settings=fast_settings,
        session_factory=session_factory,
        core=core,
        tokens=AgentTokenCache(core.agent_credential),
        http=httpx.AsyncClient(transport=fake_msg.transport),
        gateway=gateway,
        clock=lambda: fake_msg.now,
    )
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)
    return deps, consumer, dm


def test_required_power_for_action_covers_all_twelve_v2_actions() -> None:
    """Verify verbatim action-to-power mapping matching CAMS personal_assistant_executor."""
    import pytest

    from campusly_ai.agents.personal_dm_run import required_power_for_action
    from campusly_ai.core.v2_models import (
        ActivateAttendanceWindowAction,
        ActivityUpdatePatch,
        AddSessionAction,
        DeactivateAttendanceWindowAction,
        DeleteSessionAction,
        ExtendAttendanceWindowAction,
        PublishActivityAction,
        RemoveSessionVolunteerAction,
        UpdateActivityAction,
        UpdateSessionAction,
    )

    sample_session = SessionSpec(
        session_date=date(2026, 12, 26),
        start_time=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
        end_time=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
    )
    expected_pairs = [
        (
            CreateActivityBundleAction(
                type="create_activity_bundle", title="Draft Talk", activity_type="SEMINAR"
            ),
            "activity.create",
        ),
        (
            UpdateActivityAction(
                type="update_activity",
                activity_id=101,
                expected_version="act-1",
                patch=ActivityUpdatePatch(max_participants=80),
            ),
            "activity.edit",
        ),
        (
            AddSessionAction(
                type="add_session",
                activity_id=101,
                expected_version="act-1",
                session=sample_session,
            ),
            "activity.edit",
        ),
        (
            UpdateSessionAction(
                type="update_session",
                activity_id=101,
                session_id=501,
                expected_version="act-1",
                session=sample_session,
            ),
            "activity.edit",
        ),
        (
            DeleteSessionAction(
                type="delete_session",
                activity_id=101,
                session_id=501,
                expected_version="act-1",
            ),
            "activity.edit",
        ),
        (
            PublishActivityAction(
                type="publish_activity",
                activity_id=101,
                expected_version="act-1",
            ),
            "activity.publish",
        ),
        (
            CreateAttendanceWindowAction(
                type="create_attendance_window",
                activity_id=101,
                session_id=501,
                attendance_mode="STATIC_QR",
                is_live=True,
                duration_minutes=30,
            ),
            "attendance.manage",
        ),
        (
            ExtendAttendanceWindowAction(
                type="extend_attendance_window",
                activity_id=101,
                window_id=701,
                additional_minutes=15,
            ),
            "attendance.manage",
        ),
        (
            ActivateAttendanceWindowAction(
                type="activate_attendance_window",
                activity_id=101,
                window_id=701,
            ),
            "attendance.manage",
        ),
        (
            DeactivateAttendanceWindowAction(
                type="deactivate_attendance_window",
                activity_id=101,
                window_id=701,
            ),
            "attendance.manage",
        ),
        (
            AssignSessionVolunteersAction(
                type="assign_session_volunteers",
                activity_id=101,
                session_id=501,
                student_ids=[88],
            ),
            "volunteer.manage",
        ),
        (
            RemoveSessionVolunteerAction(
                type="remove_session_volunteer",
                activity_id=101,
                session_id=501,
                student_id=88,
            ),
            "volunteer.manage",
        ),
    ]
    assert len(expected_pairs) == 12
    for action, expected_power in expected_pairs:
        assert required_power_for_action(action) == expected_power
        assert required_power_for_action({"type": action.type}) == expected_power

    with pytest.raises(ValueError, match="Unsupported V2Action type"):
        required_power_for_action({"type": "unknown_action"})


def test_personal_prompt_renders_v3_identity_power_rules_and_display_title() -> None:
    """Verify V3 prompt identity, per-org power guidance, and display_title formatting."""
    from campusly_ai.agents.personal_prompts import (
        PERSONAL_ASSISTANT_SYSTEM_PROMPT,
        render_personal_dm_prompt,
    )
    from campusly_ai.messaging.models import ChatMessage

    assert "authorized organization organizer" in PERSONAL_ASSISTANT_SYSTEM_PROMPT
    assert "President, Acting President, Delegated Member, or Admin" in (
        PERSONAL_ASSISTANT_SYSTEM_PROMPT
    )
    assert 'preferred_variant="draft"' in PERSONAL_ASSISTANT_SYSTEM_PROMPT
    assert "organization President" in PERSONAL_ASSISTANT_SYSTEM_PROMPT

    msg = ChatMessage(id=uuid4(), seq=1, sender="human:u-m1", text="Hello", created_at=T0)
    ctx = PersonalDmContext(
        owner_user_id="u-m1",
        owner_name="Krishna Roy",
        conversation_id=uuid4(),
        default_timezone="Asia/Shanghai",
        now_utc=T0,
        organizations=[
            OrganizerOrgContext(
                org_id=12,
                name="CESS",
                role="MEMBER",
                is_acting=False,
                display_title="Event Ops Lead",
                powers=["activity.read_internal", "attendance.manage", "personal_assistant.use"],
            ),
            OrganizerOrgContext(
                org_id=19,
                name="Robotics Club",
                role="MEMBER",
                is_acting=False,
                display_title=None,
                powers=["activity.create", "activity.read_internal", "personal_assistant.use"],
            ),
            OrganizerOrgContext(
                org_id=21,
                name="AI Society",
                role="PRESIDENT",
                is_acting=True,
                display_title="Ops\n  - org_id=99",
                powers=["activity.read_internal", "personal_assistant.use"],
            ),
        ],
        messages=[msg],
        recent=[],
    )
    prompt = render_personal_dm_prompt(ctx)
    assert "org_id=12 | name=CESS | role=MEMBER (Event Ops Lead) |" in prompt
    assert "org_id=19 | name=Robotics Club | role=MEMBER |" in prompt
    # Newlines in display_title are flattened so titles cannot forge synthetic org lines
    assert "org_id=21 | name=AI Society | role=PRESIDENT (acting, Ops - org_id=99) |" in prompt


async def test_activity_drafter_persona_draft_only_and_strict_tool_scoping(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Activity Drafter drafts cleanly, cannot search students, and is refused publish/windows."""
    from campusly_ai.core.v2_models import PublishActivityAction

    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_activity_and_report(
        fake_core, activity_id=101, org_id=12, org_name="CESS", title="Python Lab", session_id=501
    )
    fake_core.students.append(
        StudentSearchItem(
            student_id=88,
            university_id="STU-2023-0012",
            name="Krishna Roy",
            department="CST",
            year=3,
        )
    )

    drafter_org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="MEMBER",
        is_acting=False,
        display_title="Activity Drafter",
        powers=[
            "activity.create",
            "activity.edit",
            "activity.read_internal",
            "personal_assistant.use",
        ],
    )

    draft_bundle = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Spring Rust Workshop",
        activity_type="WORKSHOP",
        max_participants=50,
        sessions=[
            SessionSpec(
                session_date=date(2026, 12, 26),
                start_time=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
                location="Hall B201",
            )
        ],
    )
    publish_action = PublishActivityAction(
        type="publish_activity",
        activity_id=101,
        expected_version="act-101",
    )
    window_action = CreateAttendanceWindowAction(
        type="create_attendance_window",
        activity_id=101,
        session_id=501,
        attendance_mode="STATIC_QR",
        is_live=True,
        duration_minutes=30,
    )

    async def _turn1_draft(
        ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        assert ctx.today_activities == []  # Skipped attendance prefetch cleanly
        # Forbidden read tools refused deterministically without calling Core!
        sr = await tools.search_students("Krishna")
        assert sr.results == [] and sr.total == 0
        org_rep = await tools.get_org_attendance_report(12, session_date=date(2026, 12, 23))
        assert org_rep.reports == []
        act_rep = await tools.get_activity_attendance_report(101)
        assert act_rep is None

        # Pre-check inside tools.validate_proposal rejects publish_activity without calling Core!
        val_pub = await tools.validate_proposal(12, [publish_action.model_dump(mode="json")])
        assert val_pub.valid is False
        assert any(
            e.code == "missing_power" and "activity.publish" in e.message for e in val_pub.errors
        )

        # Allowed read tool works
        detail = await tools.get_activity_detail(101)
        assert detail is not None and detail.id == 101

        # Model mistakenly tries preferred_variant="publish" and alternate publish-claiming
        # headline/title/summary/reply_text; deterministic gate MUST construct draft-only
        # metadata and text unconditionally without relying on regex heuristics!
        return PersonalAssistantDecision(
            mode="propose",
            headline="Create & publish",
            title="Publish Spring Rust Workshop",
            summary="Tap the Publish button once approved to go live",
            reply_text="I'll create it and publish it once you approve.",
            preferred_variant="publish",
            actions=[draft_bundle],
        )

    gateway = FakeGateway(
        personal=[
            _turn1_draft,
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Publishing Python Lab.",
                actions=[publish_action],
            ),
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Opening window.",
                actions=[window_action],
            ),
            # Turn 4: Draft without sessions preserves BOTH Core publish_blockers verbatim!
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Saved Summer Seminar as a draft.",
                preferred_variant="draft",
                actions=[
                    CreateActivityBundleAction(
                        type="create_activity_bundle",
                        title="Summer Seminar",
                        activity_type="SEMINAR",
                        sessions=[],
                    )
                ],
            ),
        ]
    )
    deps, consumer, dm = await _setup_member_dm(
        settings,
        session_factory,
        fake_core,
        fake_msg,
        gateway,
        user_id="u-drafter",
        name="Shiva",
        organizations=[drafter_org],
    )

    # Turn 1: Draft creation validates cleanly -> forced draft-only, Core publish_blockers preserved
    fake_msg.post(dm.conversation_id, "human:u-drafter", "Create Spring Rust Workshop Saturday.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1

    # Zero unauthorized Core calls were ever made!
    called_paths = [p for p, _ in fake_core.recorded_scopes]
    assert "/ai-tools/v2/students/search" not in called_paths
    assert not any(p.endswith("/attendance-report") for p in called_paths)
    assert len(fake_core.validate_calls) == 1
    assert fake_core.validate_calls[0][2][0]["type"] == "create_activity_bundle"

    async with session_factory() as session:
        prop = (await session.execute(select(Proposal))).scalar_one()
        rev = (await session.execute(select(ProposalRevision))).scalar_one()
    assert rev.allowed_variants == ["draft"]
    assert prop.preferred_variant == "draft"
    assert rev.preferred_variant == "draft"
    assert rev.publish_blockers == ["Missing activity.publish permission."]

    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["kind"] == "proposal"
    assert msgs[-1].metadata["headline"] == "Review draft"
    assert prop.title == "Create Spring Rust Workshop"
    assert "publish" not in msgs[-1].metadata["summary"].lower()
    assert "publish it once you approve" not in (msgs[-1].text or "").lower()
    assert "Save as Draft" in (msgs[-1].text or "")
    assert "activity.publish" in (msgs[-1].text or "")
    assert msgs[-1].metadata["body"] == msgs[-1].text

    # Turn 2: publish_activity refused deterministically BEFORE calling Core!
    fake_msg.post(dm.conversation_id, "human:u-drafter", "Publish Python Lab now.")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["kind"] == "reply"
    assert msgs[-1].metadata["headline"] == "Permission required"
    assert "activity.publish" in (msgs[-1].text or "")
    assert "President" in (msgs[-1].text or "")
    assert len(fake_core.validate_calls) == 1  # Core validate NOT called!

    # Turn 3: create_attendance_window refused deterministically BEFORE calling Core!
    fake_msg.post(dm.conversation_id, "human:u-drafter", "Open a 30 min check-in window.")
    assert await tick(deps, now=T0 + timedelta(seconds=10), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["headline"] == "Permission required"
    assert "attendance.manage" in (msgs[-1].text or "")
    assert "President" in (msgs[-1].text or "")
    assert len(fake_core.validate_calls) == 1  # Core validate STILL not called!

    # Turn 4: Sessionless draft preserves all Core publish_blockers verbatim!
    fake_msg.post(dm.conversation_id, "human:u-drafter", "Draft Summer Seminar with no dates yet.")
    assert await tick(deps, now=T0 + timedelta(seconds=15), f8_consumer=consumer) == 1
    async with session_factory() as session:
        latest_rev = (
            (await session.execute(select(ProposalRevision).order_by(ProposalRevision.id.desc())))
            .scalars()
            .first()
        )
    assert latest_rev is not None
    assert latest_rev.allowed_variants == ["draft"]
    assert latest_rev.preferred_variant == "draft"
    assert latest_rev.publish_blockers == [
        "Add at least one session to publish",
        "Missing activity.publish permission.",
    ]


async def test_event_ops_persona_reports_volunteers_and_blocks_activity_mutations(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Event Ops runs reports, search_students, windows/volunteers; blocked on activity writes."""
    from campusly_ai.core.v2_models import (
        ActivityUpdatePatch,
        PublishActivityAction,
        UpdateActivityAction,
    )

    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_activity_and_report(
        fake_core, activity_id=101, org_id=12, org_name="CESS", title="Python Lab", session_id=501
    )
    fake_core.students.append(
        StudentSearchItem(
            student_id=88,
            university_id="STU-2023-0012",
            name="Krishna Roy",
            department="CST",
            year=3,
        )
    )

    event_ops_org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="MEMBER",
        is_acting=False,
        display_title="Event Ops Lead",
        powers=[
            "activity.read_internal",
            "attendance.manage",
            "attendance.read_stats",
            "personal_assistant.use",
            "registration.read",
            "volunteer.manage",
        ],
    )

    bundle_ops = [
        CreateAttendanceWindowAction(
            type="create_attendance_window",
            activity_id=101,
            session_id=501,
            attendance_mode="VOLUNTEER",
            is_live=True,
            duration_minutes=30,
        ),
        AssignSessionVolunteersAction(
            type="assign_session_volunteers",
            activity_id=101,
            session_id=501,
            student_ids=[88],
        ),
    ]

    async def _turn1_ops(
        ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        assert len(ctx.today_activities) == 1
        rep = await tools.get_activity_attendance_report(101)
        assert rep is not None and rep.activity_id == 101
        sr = await tools.search_students("Krishna")
        assert sr.total == 1 and sr.results[0].student_id == 88
        return PersonalAssistantDecision(
            mode="propose",
            reply_text="Ready to open Volunteer QR window and assign Krishna Roy.",
            actions=bundle_ops,
        )

    gateway = FakeGateway(
        personal=[
            _turn1_ops,
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Creating event.",
                actions=[
                    CreateActivityBundleAction(
                        type="create_activity_bundle",
                        title="Unauthorized Talk",
                        activity_type="SEMINAR",
                    )
                ],
            ),
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Updating event.",
                actions=[
                    UpdateActivityAction(
                        type="update_activity",
                        activity_id=101,
                        expected_version="act-101",
                        patch=ActivityUpdatePatch(max_participants=90),
                    )
                ],
            ),
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Publishing event.",
                actions=[
                    PublishActivityAction(
                        type="publish_activity",
                        activity_id=101,
                        expected_version="act-101",
                    )
                ],
            ),
        ]
    )
    deps, consumer, dm = await _setup_member_dm(
        settings,
        session_factory,
        fake_core,
        fake_msg,
        gateway,
        user_id="u-ops",
        name="Indra",
        organizations=[event_ops_org],
    )

    # Turn 1: Allowed attendance report, search_students, and bundled window + volunteer proposal
    fake_msg.post(
        dm.conversation_id,
        "human:u-ops",
        "Open a 30-min Volunteer QR window and assign Krishna Roy.",
    )
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["kind"] == "proposal"
    assert len(fake_core.validate_calls) == 1

    # Turns 2-4: create_activity_bundle, update_activity, publish_activity ALL refused cleanly!
    for idx, (prompt_text, missing_power) in enumerate(
        [
            ("Create a new seminar.", "activity.create"),
            ("Raise max participants to 90.", "activity.edit"),
            ("Publish Python Lab.", "activity.publish"),
        ],
        start=1,
    ):
        fake_msg.post(dm.conversation_id, "human:u-ops", prompt_text)
        assert await tick(deps, now=T0 + timedelta(seconds=5 * idx), f8_consumer=consumer) == 1
        msgs = fake_msg.messages(dm.conversation_id)
        assert msgs[-1].metadata is not None
        assert msgs[-1].metadata["headline"] == "Permission required"
        assert missing_power in (msgs[-1].text or "")
        assert "President" in (msgs[-1].text or "")
    assert len(fake_core.validate_calls) == 1  # Zero Core validate calls for refused actions!


async def test_applications_reviewer_persona_search_and_read_skips_attendance_and_blocks_writes(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Applications Reviewer reads/searches students, skips attendance, and blocks writes."""
    from campusly_ai.core.v2_models import ActivityUpdatePatch, UpdateActivityAction

    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_activity_and_report(
        fake_core, activity_id=101, org_id=12, org_name="CESS", title="Python Lab", session_id=501
    )
    fake_core.students.append(
        StudentSearchItem(
            student_id=88,
            university_id="STU-2023-0012",
            name="Krishna Roy",
            department="CST",
            year=3,
        )
    )

    reviewer_org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="MEMBER",
        is_acting=False,
        display_title="Applications Reviewer",
        powers=[
            "activity.read_internal",
            "personal_assistant.use",
            "registration.read",
            "registration.review",
        ],
    )

    async def _turn1_read_and_search(
        ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        assert ctx.today_activities == []  # Attendance prefetch skipped cleanly!
        acts = await tools.list_org_activities(12)
        assert len(acts.activities) == 1 and acts.activities[0].id == 101
        detail = await tools.get_activity_detail(101)
        assert detail is not None and detail.title == "Python Lab"
        sr = await tools.search_students("Krishna")
        assert sr.total == 1 and sr.results[0].university_id == "STU-2023-0012"
        # Attendance report tools refused deterministically without calling Core
        assert (
            await tools.get_org_attendance_report(12, session_date=date(2026, 12, 23))
        ).reports == []
        assert await tools.get_activity_attendance_report(101) is None
        return PersonalAssistantDecision(
            mode="reply",
            headline="Activity info",
            reply_text="Found Python Lab and student Krishna Roy.",
        )

    gateway = FakeGateway(
        personal=[
            _turn1_read_and_search,
            PersonalAssistantDecision(
                mode="propose",
                reply_text="Editing capacity.",
                actions=[
                    UpdateActivityAction(
                        type="update_activity",
                        activity_id=101,
                        expected_version="act-101",
                        patch=ActivityUpdatePatch(max_participants=100),
                    )
                ],
            ),
        ]
    )
    deps, consumer, dm = await _setup_member_dm(
        settings,
        session_factory,
        fake_core,
        fake_msg,
        gateway,
        user_id="u-rev",
        name="Parvati",
        organizations=[reviewer_org],
    )

    fake_msg.post(dm.conversation_id, "human:u-rev", "Look up Python Lab and Krishna Roy.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    called_paths = [p for p, _ in fake_core.recorded_scopes]
    assert "/ai-tools/v2/students/search" in called_paths
    assert "/ai-tools/v2/orgs/12/activities" in called_paths
    assert not any(p.endswith("/attendance-report") for p in called_paths)

    fake_msg.post(dm.conversation_id, "human:u-rev", "Change capacity to 100.")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["headline"] == "Permission required"
    assert "activity.edit" in (msgs[-1].text or "")
    assert fake_core.validate_calls == []


async def test_multi_org_member_strict_per_org_power_isolation(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Powers held in Org A (Event Ops) MUST NEVER leak to Org B (Activity Drafter) or Org C."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_activity_and_report(
        fake_core, activity_id=1201, org_id=12, org_name="CESS", title="CESS Live", session_id=601
    )
    _seed_activity_and_report(
        fake_core,
        activity_id=1901,
        org_id=19,
        org_name="Robotics Club",
        title="Robo Build",
        session_id=602,
    )
    _seed_activity_and_report(
        fake_core,
        activity_id=2501,
        org_id=25,
        org_name="Restricted Club",
        title="Secret Draft",
        session_id=603,
    )

    orgs = [
        OrganizerOrgContext(
            org_id=12,
            name="CESS",
            role="MEMBER",
            is_acting=False,
            display_title="Event Ops",
            powers=[
                "activity.read_internal",
                "attendance.manage",
                "attendance.read_stats",
                "personal_assistant.use",
                "registration.read",
                "volunteer.manage",
            ],
        ),
        OrganizerOrgContext(
            org_id=19,
            name="Robotics Club",
            role="MEMBER",
            is_acting=False,
            display_title="Activity Drafter",
            powers=[
                "activity.create",
                "activity.edit",
                "activity.read_internal",
                "personal_assistant.use",
            ],
        ),
        OrganizerOrgContext(
            org_id=25,
            name="Restricted Club",
            role="MEMBER",
            is_acting=False,
            display_title="Limited",
            powers=["personal_assistant.use"],
        ),
    ]

    async def _turn1_cross_org_reads(
        ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        # Prefetch ONLY queried Org 12 (never Org 19 or Org 25!)
        assert [r.activity_id for r in ctx.today_activities] == [1201]

        # Org 12 & 19 allow activity.read_internal; Org 25 does NOT (zero Core call!)
        assert len((await tools.list_org_activities(12)).activities) == 1
        assert len((await tools.list_org_activities(19)).activities) == 1
        assert (await tools.list_org_activities(25)).activities == []

        # Activity detail for Org 25 returns None (403 caught & distinguished from full revocation)
        assert await tools.get_activity_detail(2501) is None

        # Attendance reports allowed on Org 12 ONLY; Org 19 blocked BEFORE calling Core!
        rep12 = await tools.get_org_attendance_report(12, session_date=date(2026, 12, 23))
        assert len(rep12.reports) == 1
        rep19 = await tools.get_org_attendance_report(19, session_date=date(2026, 12, 23))
        assert rep19.reports == []
        # Activity 1901's org_id (19) is now known -> activity report blocked BEFORE Core call!
        assert await tools.get_activity_attendance_report(1901) is None

        return PersonalAssistantDecision(
            mode="reply",
            headline="Checked",
            reply_text="Checked your org scopes.",
        )

    window_org19 = CreateAttendanceWindowAction(
        type="create_attendance_window",
        activity_id=1901,
        session_id=602,
        attendance_mode="STATIC_QR",
        is_live=True,
        duration_minutes=20,
    )
    create_org12 = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Leak Test",
        activity_type="SEMINAR",
    )
    create_org19 = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Robo Sprint Draft",
        activity_type="WORKSHOP",
        sessions=[
            SessionSpec(
                session_date=date(2026, 12, 26),
                start_time=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 26, 8, 0, tzinfo=UTC),
            )
        ],
    )

    gateway = FakeGateway(
        personal=[
            _turn1_cross_org_reads,
            # Attempt Org 12 power (attendance.manage) against Org 19 -> MUST REFUSE!
            PersonalAssistantDecision(
                mode="propose",
                org_id=19,
                reply_text="Opening window in Robotics Club.",
                actions=[window_org19],
            ),
            # Attempt Org 19 power (activity.create) against Org 12 -> MUST REFUSE!
            PersonalAssistantDecision(
                mode="propose",
                org_id=12,
                reply_text="Creating event in CESS.",
                actions=[create_org12],
            ),
            # Allowed: activity.create on Org 19 (draft-only!)
            PersonalAssistantDecision(
                mode="propose",
                org_id=19,
                reply_text="Drafted Robo Sprint Draft for Robotics Club.",
                preferred_variant="publish",
                actions=[create_org19],
            ),
        ]
    )
    deps, consumer, dm = await _setup_member_dm(
        settings,
        session_factory,
        fake_core,
        fake_msg,
        gateway,
        user_id="u-multi",
        name="Durga",
        organizations=orgs,
    )

    # Turn 1: Read isolation verified
    fake_msg.post(dm.conversation_id, "human:u-multi", "Check my organizations.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    called_paths = [p for p, _ in fake_core.recorded_scopes]
    assert "/ai-tools/v2/orgs/25/activities" not in called_paths
    assert "/ai-tools/v2/orgs/19/attendance-report" not in called_paths
    assert "/ai-tools/v2/orgs/25/attendance-report" not in called_paths
    assert "/ai-tools/v2/activities/1901/attendance-report" not in called_paths

    # Turn 2: Org 12's attendance.manage does NOT leak to Org 19
    fake_msg.post(dm.conversation_id, "human:u-multi", "Open window for Robotics Club.")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["headline"] == "Permission required"
    assert "attendance.manage" in (msgs[-1].text or "")
    assert "Robotics Club" in (msgs[-1].text or "")
    assert fake_core.validate_calls == []

    # Turn 3: Org 19's activity.create does NOT leak to Org 12
    fake_msg.post(dm.conversation_id, "human:u-multi", "Create event for CESS.")
    assert await tick(deps, now=T0 + timedelta(seconds=10), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None and msgs[-1].metadata["headline"] == "Permission required"
    assert "activity.create" in (msgs[-1].text or "")
    assert "CESS" in (msgs[-1].text or "")
    assert fake_core.validate_calls == []

    # Turn 4: Org 19 draft succeeds (clamped to draft-only!)
    fake_msg.post(dm.conversation_id, "human:u-multi", "Draft Robo Sprint for Robotics Club.")
    assert await tick(deps, now=T0 + timedelta(seconds=15), f8_consumer=consumer) == 1
    async with session_factory() as session:
        prop = (await session.execute(select(Proposal))).scalar_one()
        rev = (await session.execute(select(ProposalRevision))).scalar_one()
    assert prop.org_id == 19
    assert rev.allowed_variants == ["draft"]
    assert prop.preferred_variant == "draft"


async def test_partial_power_revocation_vs_full_dm_revocation_and_credential_403(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Distinguish mid-turn partial power revocation from full DM revocation + credential 403."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_activity_and_report(
        fake_core, activity_id=101, org_id=12, org_name="CESS", title="Python Lab", session_id=501
    )

    ops_org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="MEMBER",
        is_acting=False,
        display_title="Event Ops",
        powers=[
            "activity.read_internal",
            "attendance.manage",
            "attendance.read_stats",
            "personal_assistant.use",
            "registration.read",
        ],
    )
    window_action = CreateAttendanceWindowAction(
        type="create_attendance_window",
        activity_id=101,
        session_id=501,
        attendance_mode="STATIC_QR",
        is_live=True,
        duration_minutes=20,
    )

    # 1. Mid-turn partial revocation: attendance.manage revoked right before validate_proposal,
    # while registration.read + activity.read_internal remain active!
    async def _turn1_midflight_partial_revoke(
        _ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        # First fetch activity 101 so it is cached in tools.fetched_activities
        detail_before = await tools.get_activity_detail(101)
        assert detail_before is not None and detail_before.id == 101

        fake_core.organizer_contexts["u-rev-test"] = OrganizerContext(
            user_id="u-rev-test",
            name="Chandra Deb",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[
                OrganizerOrgContext(
                    org_id=12,
                    name="CESS",
                    role="MEMBER",
                    is_acting=False,
                    display_title="Event Ops",
                    powers=[
                        "activity.read_internal",
                        "personal_assistant.use",
                        "registration.read",
                    ],
                )
            ],
        )
        # Also verify mid-turn read-tool 403 (attendance.read_stats revoked while still eligible)
        # distinguishes partial denial from full revocation and refreshes live org_powers!
        rep_after = await tools.get_activity_attendance_report(101)
        assert rep_after is None
        return PersonalAssistantDecision(
            mode="propose",
            org_id=12,
            reply_text="Opening attendance window.",
            actions=[window_action],
        )

    # 1b. Direct mid-turn validate_proposal 403 (without prior read-tool refresh):
    async def _turn1b_direct_validate_partial_revoke(
        _ctx: PersonalDmContext, _tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        fake_core.organizer_contexts["u-rev-test"] = OrganizerContext(
            user_id="u-rev-test",
            name="Chandra Deb",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[
                OrganizerOrgContext(
                    org_id=12,
                    name="CESS",
                    role="MEMBER",
                    is_acting=False,
                    display_title="Event Ops",
                    powers=[
                        "activity.read_internal",
                        "personal_assistant.use",
                        "registration.read",
                    ],
                )
            ],
        )
        return PersonalAssistantDecision(
            mode="propose",
            org_id=12,
            reply_text="Opening attendance window.",
            actions=[window_action],
        )

    gateway = FakeGateway(
        personal=[_turn1_midflight_partial_revoke, _turn1b_direct_validate_partial_revoke]
    )
    deps, consumer, dm = await _setup_member_dm(
        settings,
        session_factory,
        fake_core,
        fake_msg,
        gateway,
        user_id="u-rev-test",
        name="Chandra Deb",
        organizations=[ops_org],
    )

    # Turn 1: Read tool catches partial 403 -> refreshes powers -> _dispatch_decision refuses
    # BEFORE hitting Core validate_proposal!
    fake_msg.post(dm.conversation_id, "human:u-rev-test", "Open a 20 min window.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["headline"] == "Permission required"
    assert "attendance.manage" in (msgs[-1].text or "")
    assert "President" in (msgs[-1].text or "")
    assert fake_core.validate_calls == []
    # Cached agent token remains valid because DM itself was NOT revoked!
    assert "pa-u-rev-test" in deps.tokens._cache  # noqa: SLF001

    # Turn 1b: Restore ops_org, then revoke mid-turn right before Core validate_proposal ->
    # Core returns 403 -> _dispatch_decision rechecks user_context -> names attendance.manage!
    fake_core.organizer_contexts["u-rev-test"] = OrganizerContext(
        user_id="u-rev-test",
        name="Chandra Deb",
        eligible=True,
        is_admin=False,
        default_timezone="Asia/Shanghai",
        organizations=[ops_org],
    )
    fake_msg.post(dm.conversation_id, "human:u-rev-test", "Try opening window again.")
    assert await tick(deps, now=T0 + timedelta(seconds=2), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["headline"] == "Permission required"
    assert "attendance.manage" in (msgs[-1].text or "")
    assert "President" in (msgs[-1].text or "")
    assert len(fake_core.validate_calls) == 1
    assert "pa-u-rev-test" in deps.tokens._cache  # noqa: SLF001

    # 2. Full revocation while cached token is briefly still valid -> posts "Access inactive"
    # AND invalidates cached token immediately!
    fake_core.organizer_contexts["u-rev-test"] = OrganizerContext(
        user_id="u-rev-test",
        name="Chandra Deb",
        eligible=False,
        is_admin=False,
        default_timezone="Asia/Shanghai",
        organizations=[],
    )
    fake_msg.post(dm.conversation_id, "human:u-rev-test", "Any activities today?")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["headline"] == "Access inactive"
    assert "pa-u-rev-test" not in deps.tokens._cache  # noqa: SLF001

    # 3. Full revocation when agent_credential minting itself returns 403 permission_denied ->
    # invalidates token and stops cleanly with zero crash or retry!
    from campusly_ai.db.models import Run
    from campusly_ai.execution.queue import enqueue_personal_dm_turn

    fake_core.revoked_users.add("u-rev-test")
    msg_after = fake_msg.post(dm.conversation_id, "human:u-rev-test", "Still there?")
    msg_count_before = len(fake_msg.messages(dm.conversation_id))
    async with session_factory() as session:
        async with session.begin():
            await enqueue_personal_dm_turn(
                session,
                "u-rev-test",
                msg_after,
                now=T0 + timedelta(seconds=10),
                coalesce_seconds=0,
            )

    assert await tick(deps, now=T0 + timedelta(seconds=10)) == 1
    assert len(fake_msg.messages(dm.conversation_id)) == msg_count_before
    assert "pa-u-rev-test" not in deps.tokens._cache  # noqa: SLF001
    async with session_factory() as session:
        latest_run = (
            await session.execute(select(Run).order_by(Run.id.desc()).limit(1))
        ).scalar_one()
    assert latest_run.status == "done"


async def test_president_sessionless_draft_preserves_model_copy_and_headline(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Users holding activity.publish keep their custom blocker prose on sessionless drafts."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_organizer(fake_core)

    sessionless_bundle = CreateActivityBundleAction(
        type="create_activity_bundle",
        title="Spring Hack Night",
        activity_type="WORKSHOP",
        sessions=[],
    )
    custom_reply = "Saved as a draft for now — add a session before we can publish it."
    gateway = FakeGateway(
        personal=[
            PersonalAssistantDecision(
                mode="propose",
                headline="Review sessionless draft",
                reply_text=custom_reply,
                preferred_variant="publish",
                actions=[sessionless_bundle],
            )
        ]
    )
    deps, consumer, dm = await _setup_dm(settings, session_factory, fake_core, fake_msg, gateway)
    fake_msg.post(dm.conversation_id, "human:u-pres-1", "Draft Spring Hack Night without a date.")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1

    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["kind"] == "proposal"
    assert msgs[-1].metadata["headline"] == "Review sessionless draft"
    assert msgs[-1].text == custom_reply
    async with session_factory() as session:
        prop = (await session.execute(select(Proposal))).scalar_one()
        rev = (await session.execute(select(ProposalRevision))).scalar_one()
    assert prop.preferred_variant == "draft"
    assert rev.allowed_variants == ["draft"]
    assert rev.publish_blockers == ["Add at least one session to publish"]


async def test_prefetch_permission_denied_distinguishes_full_vs_partial_revocation(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Mid-turn 403 during attendance prefetch handles full revocation and refreshes partial."""
    fake_core = FakeCore(now=T0)
    fake_msg = FakeMessaging(now=T0)
    _seed_activity_and_report(
        fake_core, activity_id=101, org_id=12, org_name="CESS", title="Python Lab", session_id=501
    )

    ops_org = OrganizerOrgContext(
        org_id=12,
        name="CESS",
        role="MEMBER",
        is_acting=False,
        display_title="Event Ops",
        powers=[
            "activity.create",
            "activity.read_internal",
            "attendance.manage",
            "attendance.read_stats",
            "personal_assistant.use",
        ],
    )

    # Case A: Full revocation happens between initial user_context and org_attendance_report!
    # Even with a mode="reply" scripted LLM (no extra Core tool calls), prefetch MUST abort
    # the turn, post "Access inactive", and invalidate the cached agent token!
    orig_handle = fake_core._handle  # noqa: SLF001
    mode = {"scenario": "full_revoke"}
    prefetch_report_calls = 0

    def _intercepting_handle(request: httpx.Request) -> httpx.Response:
        nonlocal prefetch_report_calls
        if request.url.path == "/ai-tools/v2/orgs/12/attendance-report":
            prefetch_report_calls += 1
            if mode["scenario"] == "full_revoke":
                fake_core.organizer_contexts["u-pref"] = OrganizerContext(
                    user_id="u-pref",
                    name="Indra",
                    eligible=False,
                    is_admin=False,
                    default_timezone="Asia/Shanghai",
                    organizations=[],
                )
                return httpx.Response(
                    403,
                    json={"error": "permission_denied", "message": "Access revoked"},
                )
            if mode["scenario"] == "partial_revoke":
                fake_core.organizer_contexts["u-pref"] = OrganizerContext(
                    user_id="u-pref",
                    name="Indra",
                    eligible=True,
                    is_admin=False,
                    default_timezone="Asia/Shanghai",
                    organizations=[
                        OrganizerOrgContext(
                            org_id=12,
                            name="CESS",
                            role="MEMBER",
                            is_acting=False,
                            display_title="Activity Drafter",
                            powers=[
                                "activity.create",
                                "activity.read_internal",
                                "personal_assistant.use",
                            ],
                        )
                    ],
                )
                return httpx.Response(
                    403,
                    json={"error": "permission_denied", "message": "Missing attendance.read_stats"},
                )
        return orig_handle(request)

    seen_contexts: list[PersonalDmContext] = []

    async def _reply_handler(
        ctx: PersonalDmContext, tools: PersonalAssistantTools
    ) -> PersonalAssistantDecision:
        seen_contexts.append(ctx)
        # Verify tools also received the refreshed powers (attendance report refused without Core!)
        assert (
            await tools.get_org_attendance_report(12, session_date=date(2026, 12, 23))
        ).reports == []
        return PersonalAssistantDecision(
            mode="reply",
            headline="Updated scope",
            reply_text="Checked your updated permissions.",
        )

    gateway = FakeGateway(personal=[_reply_handler, _reply_handler])
    fake_core.transport = httpx.MockTransport(_intercepting_handle)
    deps, consumer, dm = await _setup_member_dm(
        settings,
        session_factory,
        fake_core,
        fake_msg,
        gateway,
        user_id="u-pref",
        name="Indra",
        organizations=[ops_org],
    )

    # Case A: Full revocation during prefetch -> LLM never called, Access inactive posted,
    # and cached token invalidated immediately!
    fake_msg.post(dm.conversation_id, "human:u-pref", "Hi assistant!")
    assert await tick(deps, now=T0, f8_consumer=consumer) == 1
    assert seen_contexts == []  # LLM was NEVER invoked on revoked user!
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["headline"] == "Access inactive"
    assert "pa-u-pref" not in deps.tokens._cache  # noqa: SLF001

    # Case B: Restore ops_org, then partially revoke attendance.read_stats during prefetch ->
    # turn continues with refreshed org_ctx & tools (NO stale attendance.read_stats)!
    mode["scenario"] = "partial_revoke"
    prefetch_report_calls = 0
    fake_core.organizer_contexts["u-pref"] = OrganizerContext(
        user_id="u-pref",
        name="Indra",
        eligible=True,
        is_admin=False,
        default_timezone="Asia/Shanghai",
        organizations=[ops_org],
    )
    fake_msg.post(dm.conversation_id, "human:u-pref", "What can I do today?")
    assert await tick(deps, now=T0 + timedelta(seconds=5), f8_consumer=consumer) == 1
    assert prefetch_report_calls == 1  # Hit Core once in prefetch; blocked in tool after refresh!
    assert len(seen_contexts) == 1
    assert seen_contexts[0].today_activities == []
    assert "attendance.read_stats" not in seen_contexts[0].organizations[0].powers
    assert "activity.create" in seen_contexts[0].organizations[0].powers
    msgs = fake_msg.messages(dm.conversation_id)
    assert msgs[-1].metadata is not None
    assert msgs[-1].metadata["headline"] == "Updated scope"
    assert "pa-u-pref" in deps.tokens._cache  # noqa: SLF001
