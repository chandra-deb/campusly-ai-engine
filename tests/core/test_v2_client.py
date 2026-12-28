"""Tests for CoreClient V2 `/ai-tools/v2/*` endpoints, strict DTOs, and C7 hashing."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from campusly_ai.auth.ai_tokens import sign_ai_token
from campusly_ai.core.client import CoreClient, CoreContractError, CorePermissionDenied
from campusly_ai.core.v2_models import (
    ActivityAttendanceReport,
    ActivityUpdatePatch,
    AttendanceCompletionStats,
    AttendanceReportSession,
    AttendanceReportWindow,
    CreateActivityBundleAction,
    OrganizerActivityDetail,
    OrganizerContext,
    OrganizerOrgContext,
    OrganizerSession,
    QuestionnaireQuestion,
    SessionSpec,
    StudentSearchItem,
    UpdateActivityAction,
    canonicalize_v2_actions,
    compute_proposal_content_hash,
)
from tests.fakes.core import FakeCore
from tests.keys import generate_keypair

T0 = datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC)


def _make_v2_client(fake: FakeCore) -> CoreClient:
    pair = generate_keypair("ai-v2-k1")
    fake._ai_public_key = pair.public_key  # noqa: SLF001

    def _sign(scopes: frozenset[str]) -> str:
        return sign_ai_token(
            private_key=pair.private_key,
            kid=pair.kid,
            issuer="campusly-ai",
            scopes=scopes,
            now=T0,
        )

    return CoreClient(httpx.AsyncClient(transport=fake.transport), "http://core.test", _sign)


def _seed_fake_core() -> FakeCore:
    fake = FakeCore(now=T0)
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
                        "activity.create",
                        "activity.edit",
                        "activity.publish",
                        "attendance.read_stats",
                        "attendance.manage",
                        "volunteer.manage",
                    ],
                )
            ],
        )
    )
    fake.add_organizer_activity(
        OrganizerActivityDetail(
            id=101,
            org_id=12,
            org_name="CESS",
            title="Python Workshop",
            description="Hands-on Python 3.12",
            category="Technology",
            type="WORKSHOP",
            status="ACTIVE",
            entry_mode="REGISTERED",
            registration_mode="INDIVIDUAL",
            max_participants=60,
            has_waitlist=True,
            waitlist_max=20,
            requires_approval=False,
            updated_at=T0,
            registered_count=55,
            waitlist_count=0,
            pending_approval_count=0,
            version="act-1122334455667788",
            sessions=[
                OrganizerSession(
                    id=501,
                    session_number=1,
                    session_date=date(2026, 12, 23),
                    start_time=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
                    end_time=datetime(2026, 12, 23, 9, 0, 0, tzinfo=UTC),
                    location="Engineering Hall B201",
                    status="ACTIVE",
                    window_count=1,
                    volunteer_count=1,
                )
            ],
        )
    )
    fake.attendance_reports[101] = ActivityAttendanceReport(
        activity_id=101,
        org_id=12,
        title="Python Workshop",
        status="ACTIVE",
        entry_mode="REGISTERED",
        total_registered=60,
        sessions=[
            AttendanceReportSession(
                session_id=501,
                session_number=1,
                session_date=date(2026, 12, 23),
                location="Engineering Hall B201",
                start_time=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
                end_time=datetime(2026, 12, 23, 9, 0, 0, tzinfo=UTC),
                status="ACTIVE",
                total_windows=1,
                completion_stats=AttendanceCompletionStats(
                    completed_all=44, completed_partial=0, completed_none=16
                ),
                windows=[
                    AttendanceReportWindow(
                        window_id=701,
                        window_number=1,
                        attendance_mode="VOLUNTEER",
                        opens_at=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
                        closes_at=datetime(2026, 12, 23, 6, 30, 0, tzinfo=UTC),
                        is_active=True,
                        is_expired=False,
                        total_scanned=44,
                        scan_percentage=73.3,
                    )
                ],
                volunteers=[],
            )
        ],
    )
    fake.students.append(
        StudentSearchItem(
            student_id=88,
            university_id="STU-2023-0012",
            name="Krishna Roy",
            department="CST",
            year=3,
        )
    )
    return fake


async def test_all_seven_v2_endpoints_scopes_and_actor_header() -> None:
    fake = _seed_fake_core()
    client = _make_v2_client(fake)

    ctx = await client.user_context("u-pres-1")
    assert ctx is not None and ctx.eligible is True and ctx.organizations[0].org_id == 12

    acts = await client.list_org_activities(12, actor_id="u-pres-1", q="python")
    assert len(acts.activities) == 1 and acts.activities[0].id == 101

    detail = await client.organizer_activity(101, actor_id="u-pres-1")
    assert detail is not None and detail.version == "act-1122334455667788"

    act_rep = await client.activity_attendance_report(101, actor_id="u-pres-1", session_id=501)
    assert act_rep is not None and act_rep.total_registered == 60

    org_rep = await client.org_attendance_report(
        12, actor_id="u-pres-1", session_date=date(2026, 12, 23)
    )
    assert len(org_rep.reports) == 1 and org_rep.reports[0].activity_id == 101

    students = await client.search_students("Krishna", actor_id="u-pres-1")
    assert students.total == 1 and students.results[0].university_id == "STU-2023-0012"

    val = await client.validate_proposal(
        12,
        [
            UpdateActivityAction(
                type="update_activity",
                activity_id=101,
                expected_version="act-1122334455667788",
                patch=ActivityUpdatePatch(max_participants=80),
            )
        ],
        actor_id="u-pres-1",
    )
    assert val.valid is True
    assert val.allowed_variants == ["execute"]
    assert val.expected_versions["101"] == "act-1122334455667788"

    # Verify strict scopes and X-Campusly-Actor-Id sent on every V2 call
    expected_scopes = [
        ("/ai-tools/v2/users/u-pres-1/context", frozenset({"users:context"})),
        ("/ai-tools/v2/orgs/12/activities", frozenset({"activities:manage_read"})),
        ("/ai-tools/v2/activities/101", frozenset({"activities:manage_read"})),
        ("/ai-tools/v2/activities/101/attendance-report", frozenset({"attendance:read"})),
        ("/ai-tools/v2/orgs/12/attendance-report", frozenset({"attendance:read"})),
        ("/ai-tools/v2/students/search", frozenset({"students:search"})),
        ("/ai-tools/v2/proposals/validate", frozenset({"proposals:validate"})),
    ]
    assert fake.recorded_scopes == expected_scopes
    assert all(actor == "u-pres-1" for _, actor in fake.recorded_actors)

    # Verify update_activity.patch was dumped with exclude_unset=True (no extra nulls!)
    assert fake.validate_calls[0][2] == [
        {
            "type": "update_activity",
            "activity_id": 101,
            "expected_version": "act-1122334455667788",
            "patch": {"max_participants": 80},
        }
    ]


async def test_pa_credential_minting_and_permission_denied_fail_closed() -> None:
    fake = _seed_fake_core()
    client = _make_v2_client(fake)

    cred = await client.agent_credential("pa-u-pres-1")
    assert cred.token == "agent:pa-u-pres-1"

    # Revoke organizer role -> 403 permission_denied raises CorePermissionDenied everywhere
    fake.revoked_users.add("u-pres-1")
    with pytest.raises(CorePermissionDenied):
        await client.agent_credential("pa-u-pres-1")
    with pytest.raises(CorePermissionDenied):
        await client.user_context("u-pres-1")
    with pytest.raises(CorePermissionDenied):
        await client.list_org_activities(12, actor_id="u-pres-1")


async def test_v2_extra_forbid_rejects_leaked_fields() -> None:
    fake = _seed_fake_core()
    fake.extra_v2_fields["activity_detail"] = {"internal_secret": "leak"}
    client = _make_v2_client(fake)

    with pytest.raises(CoreContractError):
        await client.organizer_activity(101, actor_id="u-pres-1")


def test_canonical_c7_content_hash_and_action_schema_guardrails() -> None:
    pid = uuid4()
    actions = [
        {
            "type": "create_activity_bundle",
            "title": "Python Workshop — 编程工作坊",
            "activity_type": "WORKSHOP",
        }
    ]
    h_pub = compute_proposal_content_hash(
        proposal_id=pid, revision=2, org_id=12, variant="publish", actions=actions
    )
    h_draft = compute_proposal_content_hash(
        proposal_id=pid, revision=2, org_id=12, variant="draft", actions=actions
    )
    assert len(h_pub) == 64
    assert h_pub != h_draft

    expected_raw = json.dumps(
        {
            "proposal_id": str(pid),
            "revision": 2,
            "org_id": 12,
            "variant": "publish",
            "actions": actions,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    assert h_pub == hashlib.sha256(expected_raw).hexdigest()

    # Team mode, stamps, certificates strictly rejected by extra="forbid"
    with pytest.raises(ValidationError):
        canonicalize_v2_actions(
            [
                {
                    "type": "create_activity_bundle",
                    "title": "Team Hack",
                    "activity_type": "COMPETITION",
                    "registration_mode": "TEAM",
                }
            ]
        )
    with pytest.raises(ValidationError):
        canonicalize_v2_actions(
            [
                {
                    "type": "create_activity_bundle",
                    "title": "Stamp Event",
                    "activity_type": "GENERAL",
                    "stamp_rules": ["2 innovation stamps"],
                }
            ]
        )

    # create_activity_bundle MUST be sole action in a proposal
    with pytest.raises(ValueError, match="sole action"):
        canonicalize_v2_actions(
            [
                CreateActivityBundleAction(
                    type="create_activity_bundle",
                    title="Workshop",
                    activity_type="WORKSHOP",
                    sessions=[
                        SessionSpec(
                            session_date=date(2026, 12, 26),
                            start_time=datetime(2026, 12, 26, 6, 0, tzinfo=UTC),
                            end_time=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
                        )
                    ],
                ),
                {
                    "type": "activate_attendance_window",
                    "activity_id": 101,
                    "window_id": 701,
                },
            ]
        )

    # QuestionnaireQuestion rejects bool bounds and duplicate options
    with pytest.raises(ValidationError):
        QuestionnaireQuestion(id="q1", type="number", label="Age", min=True)
    with pytest.raises(ValidationError):
        QuestionnaireQuestion(id="q2", type="single_choice", label="Track", options=["AI", "AI"])


async def test_v3_member_role_display_title_extra_forbid_and_user_context_actor_header() -> None:
    """Verify V3 MEMBER role + optional display_title, strict extra='forbid', and actor header."""
    # Direct DTO validation: MEMBER with display_title, MEMBER without display_title, ADMIN
    member_with_title = OrganizerOrgContext.model_validate(
        {
            "org_id": 12,
            "name": "CESS",
            "role": "MEMBER",
            "is_acting": False,
            "display_title": "Event Ops Lead",
            "powers": [
                "activity.read_internal",
                "attendance.manage",
                "attendance.read_stats",
                "personal_assistant.use",
                "registration.read",
                "volunteer.manage",
            ],
        }
    )
    assert member_with_title.role == "MEMBER"
    assert member_with_title.display_title == "Event Ops Lead"

    member_no_title = OrganizerOrgContext.model_validate(
        {
            "org_id": 19,
            "name": "Robotics Club",
            "role": "MEMBER",
            "is_acting": False,
            "powers": ["activity.create", "activity.read_internal", "personal_assistant.use"],
        }
    )
    assert member_no_title.display_title is None

    # Legacy VICE_PRESIDENT role and unknown fields are rejected fail-closed
    with pytest.raises(ValidationError):
        OrganizerOrgContext.model_validate(
            {
                "org_id": 12,
                "name": "CESS",
                "role": "VICE_PRESIDENT",
                "is_acting": False,
                "powers": ["personal_assistant.use"],
            }
        )
    with pytest.raises(ValidationError):
        OrganizerOrgContext.model_validate(
            {
                "org_id": 12,
                "name": "CESS",
                "role": "MEMBER",
                "is_acting": False,
                "display_title": "Event Ops Lead",
                "powers": ["personal_assistant.use"],
                "unexpected_field": True,
            }
        )

    # Wire round-trip via CoreClient.user_context always sends X-Campusly-Actor-Id == user_id
    fake = FakeCore(now=T0)
    fake.add_organizer(
        OrganizerContext(
            user_id="u-member-1",
            name="Krishna Roy",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[member_with_title, member_no_title],
        )
    )
    client = _make_v2_client(fake)

    ctx_default = await client.user_context("u-member-1")
    assert ctx_default is not None
    assert ctx_default.organizations[0].role == "MEMBER"
    assert ctx_default.organizations[0].display_title == "Event Ops Lead"
    assert ctx_default.organizations[1].display_title is None

    ctx_explicit = await client.user_context("u-member-1", actor_id="u-member-1")
    assert ctx_explicit is not None
    assert fake.recorded_actors == [
        ("/ai-tools/v2/users/u-member-1/context", "u-member-1"),
        ("/ai-tools/v2/users/u-member-1/context", "u-member-1"),
    ]

    # Mismatched or blank actor_id/user_id is rejected locally before issuing HTTP call
    with pytest.raises(ValueError, match="actor_id must match user_id"):
        await client.user_context("u-member-1", actor_id="u-other")
    with pytest.raises(ValueError, match="user_id must be non-blank"):
        await client.user_context("   ")
    assert len(fake.recorded_actors) == 2

    # Extra unknown field in user_context response fails closed via CoreContractError
    fake.extra_v2_fields["user_context"] = {"leaked_flag": True}
    with pytest.raises(CoreContractError):
        await client.user_context("u-member-1")
