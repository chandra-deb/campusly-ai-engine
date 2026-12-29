"""Real-PostgreSQL tests for Launch Studio (V3.5) in campusly-ai-engine:
- Lockstep DTOs (TEAM, RelatedRoleSpec, LaunchNoticeSpec, 25-group cap, ProposalDecisionOverrides,
  CreatedRoleActivityOut, enriched OrganizerActivityDetail & OrgGroupSummaryOut / HydratedGroupOut)
- Diff & presentation for TEAM, related_roles, and post_publish_notice
- Proposal API begin-decision / finalize-decision / revert_to_pending with overrides
  and created_role_activity_ids
- Power gating for post_publish_notice + brainstorm-first prompt rules
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.personal_dm_run import _find_missing_action_powers
from campusly_ai.agents.personal_prompts import build_personal_assistant_system_prompt
from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.v2_models import (
    CreateActivityBundleAction,
    CreatedRoleActivityOut,
    HydratedActivity,
    HydratedEntities,
    HydratedGroupOut,
    LaunchNoticeSpec,
    OrgActivityListItem,
    OrganizerActivityDetail,
    OrganizerRelatedRole,
    OrgGroupSummaryOut,
    PostGroupNoticeAction,
    ProposalDecisionOverrides,
    ProposalExecutionResultOut,
    PublishActivityAction,
    ScheduleActionAction,
    canonicalize_v2_actions,
    compute_proposal_content_hash,
)
from campusly_ai.proposals.diff import (
    build_proposal_presentation,
    compute_changes_from_previous,
)
from campusly_ai.proposals.store import create_or_revise_proposal
from campusly_ai.settings import Settings
from tests.keys import KeyPair

T0 = datetime(2026, 12, 29, 8, 0, 0, tzinfo=UTC)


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


def test_v3_5_lockstep_schemas_canonicalization_and_power_checks() -> None:
    """Verify lockstep schemas, 25-group notice cap, TEAM + multi-role validation, and powers."""
    cid1 = str(uuid4())
    cid2 = str(uuid4())
    s1_start = T0 + timedelta(days=5)
    s1_end = s1_start + timedelta(hours=3)
    s2_start = T0 + timedelta(days=6)
    s2_end = s2_start + timedelta(hours=3)

    typed, canonical = canonicalize_v2_actions(
        [
            {
                "type": "create_activity_bundle",
                "title": "Spring Debate Cup",
                "activity_type": "COMPETITION",
                "registration_mode": "TEAM",
                "team_size_min": 4,
                "team_size_max": 4,
                "max_teams": 8,
                "registration_open": (T0 + timedelta(hours=1)).isoformat(),
                "registration_close": (s1_start - timedelta(hours=2)).isoformat(),
                "sessions": [
                    {
                        "session_date": s1_start.date().isoformat(),
                        "start_time": s1_start.isoformat(),
                        "end_time": s1_end.isoformat(),
                        "location": "Auditorium",
                    },
                    {
                        "session_date": s2_start.date().isoformat(),
                        "start_time": s2_start.isoformat(),
                        "end_time": s2_end.isoformat(),
                        "location": "Auditorium",
                    },
                ],
                "related_roles": [
                    {
                        "role_label": "Audience",
                        "registration_mode": "INDIVIDUAL",
                        "max_participants": 60,
                        "has_waitlist": True,
                        "waitlist_max": 20,
                    },
                    {
                        "role_label": "Judges",
                        "entry_mode": "WALK_IN",
                        "eligible_session_numbers": [2],
                    },
                ],
                "post_publish_notice": {
                    "conversation_ids": [cid1, cid2],
                    "title": "Debate Cup Open",
                    "text": "8 debate teams and 60 audience seats are open!",
                    "include_created_group": True,
                },
            }
        ]
    )
    assert len(typed) == 1
    assert isinstance(typed[0], CreateActivityBundleAction)
    assert typed[0].role_label == "Participant"
    assert canonical[0]["role_label"] == "Participant"
    assert canonical[0]["registration_mode"] == "TEAM"
    assert len(canonical[0]["related_roles"]) == 2
    assert canonical[0]["post_publish_notice"]["conversation_ids"] == [cid1, cid2]

    # Power checks require group_notice.send when post_publish_notice is attached
    missing_with_notice = _find_missing_action_powers(
        typed,
        frozenset({"activity.create", "activity.publish"}),
    )
    assert any(p == "group_notice.send" for _, _, p in missing_with_notice)
    assert (
        _find_missing_action_powers(
            typed,
            frozenset({"activity.create", "activity.publish", "group_notice.send"}),
        )
        == []
    )

    pub_with_notice = PublishActivityAction(
        type="publish_activity",
        activity_id=101,
        expected_version="act-0123456789abcdef",
        publish_children=True,
        post_publish_notice=LaunchNoticeSpec(
            conversation_ids=[cid1],
            text="Now live!",
        ),
    )
    assert any(
        p == "group_notice.send"
        for _, _, p in _find_missing_action_powers(
            [pub_with_notice],
            frozenset({"activity.publish"}),
        )
    )

    # 25-group cap on PostGroupNoticeAction (25 ok, 26 rejected)
    cids_25 = [str(uuid4()) for _ in range(25)]
    n25 = PostGroupNoticeAction(type="post_group_notice", conversation_ids=cids_25, text="Hi")
    assert len(n25.conversation_ids) == 25
    with pytest.raises(ValidationError):
        PostGroupNoticeAction(
            type="post_group_notice",
            conversation_ids=[*cids_25, str(uuid4())],
            text="Too many",
        )

    # Blank-only LaunchNoticeSpec title -> None; scheduled publish rejects notice/children
    assert LaunchNoticeSpec(conversation_ids=[cid1], title="   ", text="Hello").title is None
    with pytest.raises(ValidationError, match="post_publish_notice"):
        ScheduleActionAction.model_validate(
            {
                "type": "schedule_action",
                "title": "Scheduled Launch",
                "trigger": {"type": "at_time", "run_at": (T0 + timedelta(hours=2)).isoformat()},
                "action": {
                    "type": "publish_activity",
                    "activity_id": 101,
                    "expected_version": "act-0123456789abcdef",
                    "post_publish_notice": {"conversation_ids": [cid1], "text": "Live"},
                },
            }
        )
    with pytest.raises(ValidationError, match="publish_children"):
        ScheduleActionAction.model_validate(
            {
                "type": "schedule_action",
                "title": "Scheduled Launch Children",
                "trigger": {"type": "at_time", "run_at": (T0 + timedelta(hours=2)).isoformat()},
                "action": {
                    "type": "publish_activity",
                    "activity_id": 101,
                    "expected_version": "act-0123456789abcdef",
                    "publish_children": True,
                },
            }
        )

    # Duplicate role label & >1 WALK_IN & out-of-range eligible_session_numbers rejected
    with pytest.raises(ValidationError, match="Duplicate role_label"):
        CreateActivityBundleAction.model_validate(
            {
                "type": "create_activity_bundle",
                "title": "Dup Role",
                "activity_type": "GENERAL",
                "role_label": "Crew",
                "related_roles": [{"role_label": "crew"}],
            }
        )
    with pytest.raises(ValidationError, match="WALK_IN"):
        CreateActivityBundleAction.model_validate(
            {
                "type": "create_activity_bundle",
                "title": "Two Walkins",
                "activity_type": "GENERAL",
                "entry_mode": "WALK_IN",
                "related_roles": [{"role_label": "Audience", "entry_mode": "WALK_IN"}],
            }
        )
    with pytest.raises(ValidationError, match="eligible_session_numbers"):
        CreateActivityBundleAction.model_validate(
            {
                "type": "create_activity_bundle",
                "title": "Bad Session",
                "activity_type": "GENERAL",
                "sessions": [],
                "related_roles": [{"role_label": "Audience", "eligible_session_numbers": [1]}],
            }
        )

    # Enriched DTOs parse strictly with extra="forbid"
    grp_summary = OrgGroupSummaryOut(
        group_id=str(uuid4()),
        conversation_id=cid1,
        name="Debate HQ",
        assistant_enabled=True,
        caller_is_member=True,
        caller_role="manager",
        can_post_notice=True,
        can_manage_assistant=True,
        group_kind="org",
        activity_title=None,
        is_recent_activity_group=False,
        created_at=T0,
    )
    assert grp_summary.group_kind == "org"

    detail = OrganizerActivityDetail(
        id=101,
        org_id=12,
        org_name="Debate Society",
        title="Spring Debate Cup",
        type="COMPETITION",
        status="PUBLISHED",
        entry_mode="REGISTERED",
        registration_mode="TEAM",
        role_label="Participants",
        team_size_min=4,
        team_size_max=4,
        max_teams=8,
        team_grace_seconds=1800,
        related_roles=[
            OrganizerRelatedRole(
                activity_id=102,
                role_label="Audience",
                title="Spring Debate Cup",
                status="PUBLISHED",
                entry_mode="REGISTERED",
                registration_mode="INDIVIDUAL",
                max_participants=60,
                has_waitlist=True,
                waitlist_max=20,
                eligible_session_numbers=[1, 2],
            )
        ],
        has_waitlist=False,
        requires_approval=False,
        updated_at=T0,
        registered_count=0,
        waitlist_count=0,
        pending_approval_count=0,
        version="act-0123456789abcdef",
    )
    assert detail.related_roles[0].role_label == "Audience"

    list_item = OrgActivityListItem(
        id=101,
        org_id=12,
        title="Spring Debate Cup",
        type="COMPETITION",
        status="PUBLISHED",
        entry_mode="REGISTERED",
        registration_mode="TEAM",
        registered_count=0,
        session_count=2,
        updated_at=T0,
        role_label="Participants",
        related_role_count=2,
        team_size_min=4,
        team_size_max=4,
        max_teams=8,
    )
    assert list_item.related_role_count == 2


def test_v3_5_diff_presentation_and_brainstorm_prompts() -> None:
    """Verify diff & presentation for TEAM, related_roles, post_publish_notice, and prompts."""
    cid1 = str(uuid4())
    cid2 = str(uuid4())
    s_start = (T0 + timedelta(days=3)).isoformat()
    s_end = (T0 + timedelta(days=3, hours=2)).isoformat()

    prev = [
        {
            "type": "create_activity_bundle",
            "title": "Spring Debate Cup",
            "activity_type": "COMPETITION",
            "registration_mode": "TEAM",
            "team_size_min": 3,
            "team_size_max": 4,
            "max_teams": 8,
            "sessions": [
                {
                    "session_date": "2027-01-01",
                    "start_time": s_start,
                    "end_time": s_end,
                    "location": "Hall A",
                }
            ],
            "related_roles": [
                {"role_label": "Audience", "max_participants": 50},
            ],
            "post_publish_notice": {
                "conversation_ids": [cid1],
                "title": "Debate Cup",
                "text": "Register now!",
                "save_as_knowledge": False,
                "include_created_group": False,
            },
        }
    ]
    nxt = [
        {
            **prev[0],
            "team_size_min": 4,
            "related_roles": [
                {"role_label": "Audience", "max_participants": 60},
                {"role_label": "Judges", "entry_mode": "WALK_IN"},
            ],
            "post_publish_notice": {
                "conversation_ids": [cid1, cid2],
                "title": "Debate Cup Open",
                "text": "Register now!",
                "save_as_knowledge": True,
                "include_created_group": True,
            },
        }
    ]
    changes = compute_changes_from_previous(prev, nxt, tz_name="Asia/Shanghai")
    assert any("Min team size: 3 → 4" in c for c in changes)
    assert any("Updated role Audience" in c for c in changes)
    assert any("Added role: Judges" in c for c in changes)
    assert any("Launch announcement groups: 1 → 2" in c for c in changes)
    assert any("save as knowledge: no → yes" in c for c in changes)

    # Swapping same-count target group + updating knowledge_topic/statement produces clean diffs
    swapped_notice = compute_changes_from_previous(
        prev,
        [
            {
                **prev[0],
                "post_publish_notice": {
                    "conversation_ids": [cid2],
                    "title": "Debate Cup",
                    "text": "Register now!",
                    "save_as_knowledge": False,
                    "knowledge_topic": "Debate Info",
                    "knowledge_statement": "Bring student ID.",
                    "include_created_group": False,
                },
            }
        ],
        tz_name="Asia/Shanghai",
    )
    assert "Updated launch announcement target groups" in swapped_notice
    assert "Updated launch announcement knowledge topic" in swapped_notice
    assert "Updated launch announcement knowledge statement" in swapped_notice

    kind, title, summary = build_proposal_presentation(
        nxt,
        hydrated=HydratedEntities(
            groups=[
                HydratedGroupOut(
                    group_id=str(uuid4()),
                    conversation_id=cid1,
                    name="Debate HQ",
                    assistant_enabled=True,
                    group_kind="org",
                )
            ]
        ),
        tz_name="Asia/Shanghai",
    )
    assert kind == "create_activity_bundle"
    assert title == "Create Spring Debate Cup"
    assert "8 teams (4/team)" in summary
    assert "+ Audience, Judges" in summary
    assert "Announce to 2 groups" in summary

    pub_kind, pub_title, pub_summary = build_proposal_presentation(
        [
            {
                "type": "publish_activity",
                "activity_id": 55,
                "expected_version": "act-0123456789abcdef",
                "create_group": True,
                "publish_children": True,
                "post_publish_notice": {
                    "conversation_ids": [cid1, cid2],
                    "text": "Live now!",
                },
            }
        ],
        hydrated=HydratedEntities(
            activities=[HydratedActivity(id=55, title="Debate Cup", status="DRAFT")]
        ),
        tz_name="Asia/Shanghai",
    )
    assert pub_kind == "publish_activity"
    assert pub_title == "Publish Debate Cup"
    assert "linked roles" in pub_summary
    assert "announce to 2 groups" in pub_summary

    # Prompt includes Brainstorm-First discipline, cluster translation, and drops TEAM refusal
    prompt = build_personal_assistant_system_prompt(scheduler_slice1_enabled=True)
    assert "Brainstorm-First Discipline" in prompt
    assert "Build Launch Card" in prompt
    assert "post_publish_notice" in prompt
    assert "is_recent_activity_group" in prompt
    assert "Team mode is not yet supported" not in prompt


@pytest.mark.asyncio
async def test_proposals_api_overrides_and_created_role_activity_ids_persistence(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    core_keypair: tuple[KeyPair, object],
) -> None:
    """Verify begin-decision overrides/cancel guard, C7 hash binding, and finalize persistence."""
    core_pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory)
    cid1 = str(uuid4())
    cid2 = str(uuid4())
    s_start = (T0 + timedelta(days=4)).isoformat()
    s_end = (T0 + timedelta(days=4, hours=2)).isoformat()

    _, canonical_actions = canonicalize_v2_actions(
        [
            {
                "type": "create_activity_bundle",
                "title": "Debate Cup",
                "activity_type": "COMPETITION",
                "registration_mode": "TEAM",
                "team_size_min": 4,
                "team_size_max": 4,
                "max_teams": 8,
                "registration_open": (T0 + timedelta(hours=1)).isoformat(),
                "registration_close": (T0 + timedelta(days=3)).isoformat(),
                "sessions": [
                    {
                        "session_date": (T0 + timedelta(days=4)).date().isoformat(),
                        "start_time": s_start,
                        "end_time": s_end,
                    }
                ],
                "related_roles": [
                    {
                        "role_label": "Audience",
                        "max_participants": 60,
                        "has_waitlist": True,
                        "waitlist_max": 20,
                    }
                ],
                "post_publish_notice": {
                    "conversation_ids": [cid1, cid2],
                    "text": "Debate Cup open!",
                },
            }
        ]
    )

    async with session_factory() as session, session.begin():
        proposal, _rev, _changes = await create_or_revise_proposal(
            session,
            owner_user_id="u-pres-1",
            conversation_id=uuid4(),
            org_id=12,
            org_name="Debate Society",
            mode="propose",
            kind="create_activity_bundle",
            title="Create Debate Cup",
            summary="1 session · 8 teams (4/team) · + Audience · Announce to 2 groups",
            actions=canonical_actions,
            allowed_variants=["publish", "draft"],
            preferred_variant="publish",
            publish_blockers=[],
            warnings=[],
            expected_versions={},
            hydrated_entities=HydratedEntities(),
            cloned_from_activity_id=None,
            cloned_from_title=None,
            model_changes=[],
            source_message_id=None,
            tz_name="Asia/Shanghai",
            ttl_hours=24,
            now=T0,
        )
        pid = str(proposal.id)
    expected_hash = compute_proposal_content_hash(
        proposal_id=pid,
        revision=1,
        org_id=12,
        variant="publish",
        actions=canonical_actions,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ai.test") as client:
        # Cancel with overrides -> 422
        r_bad_cancel = await client.post(
            f"/v1/proposals/{pid}/begin-decision",
            headers=_auth_header(core_pair, scope="proposals:write", now=datetime.now(UTC)),
            json={
                "revision": 1,
                "decision": "cancel",
                "overrides": {"send_notice": False},
            },
        )
        assert r_bad_cancel.status_code == 422

        # Approve with overrides -> 200, C7 hash strictly matches immutable actions!
        r_begin = await client.post(
            f"/v1/proposals/{pid}/begin-decision",
            headers=_auth_header(core_pair, scope="proposals:write", now=datetime.now(UTC)),
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "publish",
                "overrides": {"selected_notice_conversation_ids": [cid1]},
            },
        )
        assert r_begin.status_code == 200, r_begin.text
        begin_body = r_begin.json()
        assert begin_body["content_hash"] == expected_hash

        # Revert to pending on invalid_override restores pending_approval cleanly
        r_revert = await client.post(
            f"/v1/proposals/{pid}/finalize-decision",
            headers=_auth_header(core_pair, scope="proposals:write", now=datetime.now(UTC)),
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": expected_hash,
                "execution_status": "failed",
                "execution_result": None,
                "error": {"code": "invalid_override", "message": "Unknown group"},
                "revert_to_pending": True,
            },
        )
        assert r_revert.status_code == 200, r_revert.text
        assert r_revert.json()["status"] == "pending_approval"

        # Re-begin and finalize succeeded with created_role_activity_ids & applied_overrides
        r_begin2 = await client.post(
            f"/v1/proposals/{pid}/begin-decision",
            headers=_auth_header(core_pair, scope="proposals:write", now=datetime.now(UTC)),
            json={"revision": 1, "decision": "approve", "variant": "publish"},
        )
        assert r_begin2.status_code == 200

        exec_result = ProposalExecutionResultOut(
            summary="Created and published Debate Cup (1 session, +1 role). Announced to 1 group.",
            activity_id=501,
            activity_status="PUBLISHED",
            created_role_activity_ids=[
                CreatedRoleActivityOut(activity_id=502, role_label="Audience", status="PUBLISHED")
            ],
            applied_overrides=ProposalDecisionOverrides(
                selected_notice_conversation_ids=[cid1],
                save_as_knowledge=True,
            ),
        )
        r_fin = await client.post(
            f"/v1/proposals/{pid}/finalize-decision",
            headers=_auth_header(core_pair, scope="proposals:write", now=datetime.now(UTC)),
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": expected_hash,
                "execution_status": "succeeded",
                "execution_result": exec_result.model_dump(mode="json"),
                "error": None,
                "revert_to_pending": False,
            },
        )
        assert r_fin.status_code == 200, r_fin.text
        fin_body = r_fin.json()
        assert fin_body["status"] == "executed"
        assert fin_body["execution_result"]["created_role_activity_ids"] == [
            {"activity_id": 502, "role_label": "Audience", "status": "PUBLISHED"}
        ]
        assert fin_body["execution_result"]["applied_overrides"][
            "selected_notice_conversation_ids"
        ] == [cid1]
        assert fin_body["execution_result"]["applied_overrides"]["save_as_knowledge"] is True

        # GET /v1/proposals/{pid} persists and returns identical result
        r_get = await client.get(
            f"/v1/proposals/{pid}",
            headers=_auth_header(core_pair, scope="proposals:read", now=datetime.now(UTC)),
        )
        assert r_get.status_code == 200
        assert (
            r_get.json()["execution_result"]["created_role_activity_ids"][0]["role_label"]
            == "Audience"
        )
        assert r_get.json()["execution_result"]["applied_overrides"][
            "selected_notice_conversation_ids"
        ] == [cid1]
