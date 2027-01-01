"""Tests for direct draft patching (`PATCH /v1/proposals/{id}/draft`), `edit_meta`, and prompts."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import jwt
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.personal_models import (
    ActiveProposalView,
    PersonalAssistantDecision,
    PersonalDmContext,
)
from campusly_ai.agents.personal_prompts import (
    PERSONAL_ASSISTANT_SYSTEM_PROMPT,
    render_personal_dm_prompt,
)
from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.v2_models import (
    HydratedEntities,
    OrganizerContext,
    OrganizerOrgContext,
    canonicalize_v2_actions,
    compute_proposal_content_hash,
)
from campusly_ai.db.models import PersonalDm, Proposal, ProposalRevision
from campusly_ai.deps import Deps
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.proposals.store import (
    create_member_request_proposal,
    create_or_revise_proposal,
)
from campusly_ai.settings import Settings
from campusly_ai.worker import tick
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway
from tests.keys import KeyPair

T0 = datetime(2027, 1, 1, 8, 0, 0, tzinfo=UTC)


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


def _sample_bundle_action() -> dict[str, Any]:
    raw = {
        "type": "create_activity_bundle",
        "title": "Singing Contest",
        "activity_type": "COMPETITION",
        "description": "Annual campus vocal competition",
        "entry_mode": "REGISTERED",
        "registration_mode": "INDIVIDUAL",
        "max_participants": 60,
        "has_waitlist": True,
        "waitlist_max": 20,
        "sessions": [
            {
                "session_date": "2027-01-10",
                "start_time": "2027-01-10T10:00:00Z",
                "end_time": "2027-01-10T12:00:00Z",
                "location": "Main Auditorium",
            }
        ],
        "role_label": "Singers",
        "related_roles": [
            {
                "role_label": "Audience",
                "registration_mode": "INDIVIDUAL",
                "entry_mode": "REGISTERED",
                "max_participants": 100,
                "has_waitlist": True,
                "waitlist_max": 25,
            }
        ],
    }
    _, canonical = canonicalize_v2_actions([raw])
    return canonical[0]


async def test_patch_draft_append_only_edit_meta_reset_and_decision_c7(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    core_pair, _ = core_keypair
    clock_now = [T0]
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    dm_conv = uuid4()
    base_action = _sample_bundle_action()

    async with session_factory() as session:
        async with session.begin():
            prop, rev1, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=7,
                org_name="Music Club",
                actions=[base_action],
                allowed_variants=["publish", "draft"],
                preferred_variant="publish",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="create_activity_bundle",
                title="Create Singing Contest",
                summary="Create Singing Contest",
                mode="propose",
                source_message_id=uuid4(),
                now=T0,
            )
            prop_id = prop.id
            orig_expires_at = prop.expires_at
            assert rev1.edit_meta == {
                "edit_source": "ai",
                "ai_baseline_revision": 1,
                "user_edited_paths": [],
            }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ai.test") as client:
        # 1. Legacy NULL edit_meta fallback on GET
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(ProposalRevision)
                    .where(ProposalRevision.proposal_id == prop_id, ProposalRevision.revision == 1)
                    .values(edit_meta=None)
                )
        res_get = await client.get(
            f"/v1/proposals/{prop_id}",
            headers=_auth_header(core_pair, scope="proposals:read"),
        )
        assert res_get.status_code == 200
        assert res_get.json()["edit_meta"] == {
            "edit_source": "ai",
            "ai_baseline_revision": 1,
            "user_edited_paths": [],
        }

        # 2. First direct PATCH (r1 -> r2): change max_participants 60->50 and waitlist 25->10
        clock_now[0] = T0 + timedelta(minutes=15)
        edited_r2 = deepcopy(base_action)
        edited_r2["max_participants"] = 50
        edited_r2["related_roles"][0]["waitlist_max"] = 10

        res_r2 = await client.patch(
            f"/v1/proposals/{prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "expected_revision": 1,
                "actions": [edited_r2],
                "allowed_variants": ["publish", "draft"],
                "preferred_variant": "draft",
                "publish_blockers": [],
                "warnings": ["Audience seats edited"],
                "expected_versions": {},
                "hydrated_entities": {},
                "reset_to_ai_baseline": False,
            },
        )
        assert res_r2.status_code == 200
        assert res_r2.headers.get("cache-control") == "no-store"
        body_r2 = res_r2.json()
        assert body_r2["revision"] == 2
        assert body_r2["status"] == "pending_approval"
        assert body_r2["origin"] == "self"
        assert body_r2["preferred_variant"] == "draft"
        assert body_r2["expires_at"] == orig_expires_at.isoformat().replace("+00:00", "Z")
        assert body_r2["edit_meta"] == {
            "edit_source": "user_patch",
            "ai_baseline_revision": 1,
            "user_edited_paths": [
                "actions[0].max_participants",
                "actions[0].related_roles[0].waitlist_max",
            ],
        }

        # Verify DB invariants: r1 superseded & untouched; r2 pointerless with fresh C7 hashes
        async with session_factory() as session:
            revs = list(
                (
                    await session.execute(
                        select(ProposalRevision)
                        .where(ProposalRevision.proposal_id == prop_id)
                        .order_by(ProposalRevision.revision.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert [r.revision for r in revs] == [1, 2]
            assert revs[0].status == "superseded"
            assert revs[0].actions[0]["max_participants"] == 60
            assert revs[1].status == "pending_approval"
            assert revs[1].source_message_id is None
            assert revs[1].posted_message_id is None
            expected_draft_hash = compute_proposal_content_hash(
                proposal_id=prop_id,
                revision=2,
                org_id=7,
                variant="draft",
                actions=revs[1].actions,
            )
            assert revs[1].content_hashes["draft"] == expected_draft_hash

        # 3. Stale expected_revision=1 -> 409 proposal_superseded
        res_stale = await client.patch(
            f"/v1/proposals/{prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "expected_revision": 1,
                "actions": [edited_r2],
                "allowed_variants": ["publish", "draft"],
                "preferred_variant": "draft",
            },
        )
        assert res_stale.status_code == 409
        assert res_stale.json()["error"] == "proposal_superseded"
        assert res_stale.headers.get("cache-control") == "no-store"

        # 4. Second PATCH (r2 -> r3): manually revert max_participants to 60; only waitlist edited
        clock_now[0] = T0 + timedelta(minutes=20)
        edited_r3 = deepcopy(edited_r2)
        edited_r3["max_participants"] = 60
        res_r3 = await client.patch(
            f"/v1/proposals/{prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "expected_revision": 2,
                "actions": [edited_r3],
                "allowed_variants": ["publish", "draft"],
                "preferred_variant": "publish",
            },
        )
        assert res_r3.status_code == 200
        assert res_r3.json()["revision"] == 3
        assert res_r3.json()["edit_meta"] == {
            "edit_source": "user_patch",
            "ai_baseline_revision": 1,
            "user_edited_paths": ["actions[0].related_roles[0].waitlist_max"],
        }

        # 5. Reset to AI baseline (r3 -> r4): user_edited_paths cleared, expires_at still preserved
        clock_now[0] = T0 + timedelta(minutes=25)
        res_r4 = await client.patch(
            f"/v1/proposals/{prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "expected_revision": 3,
                "actions": [base_action],
                "allowed_variants": ["publish", "draft"],
                "preferred_variant": "publish",
                "reset_to_ai_baseline": True,
            },
        )
        assert res_r4.status_code == 200
        body_r4 = res_r4.json()
        assert body_r4["revision"] == 4
        assert body_r4["expires_at"] == orig_expires_at.isoformat().replace("+00:00", "Z")
        assert body_r4["edit_meta"] == {
            "edit_source": "user_patch",
            "ai_baseline_revision": 1,
            "user_edited_paths": [],
        }

        # 6. Begin + finalize decision on pointerless revision r4 succeeds with C7 hash match
        res_begin = await client.post(
            f"/v1/proposals/{prop_id}/begin-decision",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={"revision": 4, "decision": "approve", "variant": "publish"},
        )
        assert res_begin.status_code == 200
        begin_body = res_begin.json()
        assert begin_body["revision"] == 4
        assert begin_body["content_hash"] == compute_proposal_content_hash(
            proposal_id=prop_id,
            revision=4,
            org_id=7,
            variant="publish",
            actions=begin_body["actions"],
        )

        # Patch while executing -> 409 proposal_executing
        res_exec = await client.patch(
            f"/v1/proposals/{prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "expected_revision": 4,
                "actions": [edited_r2],
                "allowed_variants": ["publish", "draft"],
                "preferred_variant": "publish",
            },
        )
        assert res_exec.status_code == 409
        assert res_exec.json()["error"] == "proposal_executing"

        res_fin = await client.post(
            f"/v1/proposals/{prop_id}/finalize-decision",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "revision": 4,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": begin_body["content_hash"],
                "execution_status": "succeeded",
                "execution_result": {"summary": "Published Singing Contest"},
            },
        )
        assert res_fin.status_code == 200
        assert res_fin.json()["status"] == "executed"

        # Patch after executed -> 409 proposal_already_decided
        res_done = await client.patch(
            f"/v1/proposals/{prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "expected_revision": 4,
                "actions": [edited_r2],
                "allowed_variants": ["publish", "draft"],
                "preferred_variant": "publish",
            },
        )
        assert res_done.status_code == 409
        assert res_done.json()["error"] == "proposal_already_decided"


async def test_patch_draft_guards_member_request_expired_variant_auth_and_foreign_owner(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    core_pair, _ = core_keypair
    clock_now = [T0]
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    dm_conv = uuid4()
    base_action = _sample_bundle_action()

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(
                    user_id="u-pres-1",
                    conversation_id=dm_conv,
                    agent_sub="pa-u-pres-1",
                )
            )
            self_prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=7,
                org_name="Music Club",
                actions=[base_action],
                allowed_variants=["draft"],
                preferred_variant="draft",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="create_activity_bundle",
                title="Singing Contest",
                summary="Singing Contest",
                mode="propose",
                now=T0,
            )
            self_prop_id = self_prop.id

    mreq_detail, created = await create_member_request_proposal(
        session_factory,
        source_proposal_id=f"{uuid4()}:1",
        owner_user_id="u-pres-1",
        conversation_id=dm_conv,
        org_id=7,
        org_name="Music Club",
        requested_by_user_id="u-member-1",
        requested_by_name="Priya",
        request_reason="Please publish",
        kind="publish_activity",
        title="Publish Singing Contest",
        summary="Publish Singing Contest",
        actions=[{"type": "publish_activity", "activity_id": 42, "expected_version": "v1"}],
        allowed_variants=["execute"],
        preferred_variant="execute",
        expected_versions={"activity:42": "v1"},
        hydrated_entities=HydratedEntities(),
        warnings=[],
        now=T0,
    )
    assert created is True

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ai.test") as client:
        # Wrong scope -> 403
        res_scope = await client.patch(
            f"/v1/proposals/{self_prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:read"),
            json={
                "expected_revision": 1,
                "actions": [base_action],
                "allowed_variants": ["draft"],
                "preferred_variant": "draft",
            },
        )
        assert res_scope.status_code == 403

        # Missing actor_id -> 401
        res_no_actor = await client.patch(
            f"/v1/proposals/{self_prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", actor_id=None),
            json={
                "expected_revision": 1,
                "actions": [base_action],
                "allowed_variants": ["draft"],
                "preferred_variant": "draft",
            },
        )
        assert res_no_actor.status_code == 401

        # Foreign owner -> 404
        res_foreign = await client.patch(
            f"/v1/proposals/{self_prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-other"),
            json={
                "expected_revision": 1,
                "actions": [base_action],
                "allowed_variants": ["draft"],
                "preferred_variant": "draft",
            },
        )
        assert res_foreign.status_code == 404
        assert res_foreign.json()["error"] == "proposal_not_found"

        # Invalid preferred_variant not in allowed_variants -> 422 invalid_variant
        res_bad_var = await client.patch(
            f"/v1/proposals/{self_prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write"),
            json={
                "expected_revision": 1,
                "actions": [base_action],
                "allowed_variants": ["draft"],
                "preferred_variant": "publish",
            },
        )
        assert res_bad_var.status_code == 422
        assert res_bad_var.json()["error"] == "invalid_variant"

        # Invalid action -> 422 invalid_actions
        res_bad_act = await client.patch(
            f"/v1/proposals/{self_prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write"),
            json={
                "expected_revision": 1,
                "actions": [{"type": "unknown_action_xyz"}],
                "allowed_variants": ["draft"],
                "preferred_variant": "draft",
            },
        )
        assert res_bad_act.status_code == 422
        assert res_bad_act.json()["error"] == "invalid_actions"

        # Member request -> 403 member_request_read_only
        res_mreq = await client.patch(
            f"/v1/proposals/{mreq_detail.proposal_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write"),
            json={
                "expected_revision": 1,
                "actions": [
                    {"type": "publish_activity", "activity_id": 42, "expected_version": "v1"}
                ],
                "allowed_variants": ["execute"],
                "preferred_variant": "execute",
            },
        )
        assert res_mreq.status_code == 403
        assert res_mreq.json()["error"] == "member_request_read_only"

        # Expired proposal lazily commits expiry and returns 409 proposal_expired
        clock_now[0] = T0 + timedelta(hours=25)
        res_exp = await client.patch(
            f"/v1/proposals/{self_prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=clock_now[0]),
            json={
                "expected_revision": 1,
                "actions": [base_action],
                "allowed_variants": ["draft"],
                "preferred_variant": "draft",
            },
        )
        assert res_exp.status_code == 409
        assert res_exp.json()["error"] == "proposal_expired"

        async with session_factory() as session:
            prop_row = (
                await session.execute(select(Proposal).where(Proposal.id == self_prop_id))
            ).scalar_one()
            assert prop_row.status == "expired"


async def test_prompt_renders_user_edited_paths_and_next_dm_turn_sees_patched_revision(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    # 1. System prompt includes both Phase A1 prompt rules
    assert "user_edited_paths" in PERSONAL_ASSISTANT_SYSTEM_PROMPT
    assert "Proposal-Attached Opener Rule" in PERSONAL_ASSISTANT_SYSTEM_PROMPT
    assert "one short natural sentence" in PERSONAL_ASSISTANT_SYSTEM_PROMPT

    # 2. Direct render_personal_dm_prompt serialization check (omitted when empty)
    org = OrganizerOrgContext(
        org_id=7,
        name="Music Club",
        role="PRESIDENT",
        is_acting=False,
        powers=["activity.read_internal", "activity.create", "activity.publish"],
    )
    conv_id = uuid4()
    msg = ChatMessage(
        id=uuid4(),
        seq=1,
        sender="human:u-pres-1",
        text="Also make the description punchier",
        created_at=T0,
    )
    base_ap = ActiveProposalView(
        proposal_id=uuid4(),
        org_id=7,
        org_name="Music Club",
        revision=1,
        status="pending_approval",
        kind="create_activity_bundle",
        title="Singing Contest",
        summary="Singing Contest",
        allowed_variants=["publish", "draft"],
        preferred_variant="publish",
        actions=[_sample_bundle_action()],
    )
    prompt_without = render_personal_dm_prompt(
        PersonalDmContext(
            owner_user_id="u-pres-1",
            owner_name="Asha",
            conversation_id=conv_id,
            default_timezone="Asia/Shanghai",
            now_utc=T0,
            organizations=[org],
            messages=[msg],
            recent=[],
            active_proposal=base_ap,
        )
    )
    assert '"user_edited_paths"' not in prompt_without

    patched_ap = ActiveProposalView(
        proposal_id=base_ap.proposal_id,
        org_id=7,
        org_name="Music Club",
        revision=2,
        status="pending_approval",
        kind="create_activity_bundle",
        title="Singing Contest",
        summary="Singing Contest",
        allowed_variants=["publish", "draft"],
        preferred_variant="publish",
        actions=[_sample_bundle_action()],
        user_edited_paths=["actions[0].max_participants"],
    )
    prompt_with = render_personal_dm_prompt(
        PersonalDmContext(
            owner_user_id="u-pres-1",
            owner_name="Asha",
            conversation_id=conv_id,
            default_timezone="Asia/Shanghai",
            now_utc=T0,
            organizations=[org],
            messages=[msg],
            recent=[],
            active_proposal=patched_ap,
        )
    )
    assert '"user_edited_paths"' in prompt_with
    assert '"actions[0].max_participants"' in prompt_with

    # 3. End-to-end worker turn: after PATCH creates r2, DM turn plumbs user_edited_paths
    core_pair, _ = core_keypair
    dm_conv = uuid4()
    base_action = _sample_bundle_action()

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(
                    user_id="u-pres-1",
                    conversation_id=dm_conv,
                    agent_sub="pa-u-pres-1",
                )
            )
            prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=7,
                org_name="Music Club",
                actions=[base_action],
                allowed_variants=["publish", "draft"],
                preferred_variant="publish",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="create_activity_bundle",
                title="Singing Contest",
                summary="Singing Contest",
                mode="propose",
                now=T0,
            )
            prop_id = prop.id

    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: T0 + timedelta(minutes=5),
    )
    edited = deepcopy(base_action)
    edited["max_participants"] = 50
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://ai.test") as client:
        res_patch = await client.patch(
            f"/v1/proposals/{prop_id}/draft",
            headers=_auth_header(core_pair, scope="proposals:write", now=T0 + timedelta(minutes=5)),
            json={
                "expected_revision": 1,
                "actions": [edited],
                "allowed_variants": ["publish", "draft"],
                "preferred_variant": "publish",
            },
        )
        assert res_patch.status_code == 200

    fake_core = FakeCore()
    fake_core.organizer_contexts["u-pres-1"] = OrganizerContext(
        eligible=True,
        user_id="u-pres-1",
        name="Asha",
        is_admin=False,
        default_timezone="Asia/Shanghai",
        organizations=[
            OrganizerOrgContext(
                org_id=7,
                name="Music Club",
                role="PRESIDENT",
                is_acting=False,
                powers=["activity.read_internal", "activity.create", "activity.publish"],
            )
        ],
    )
    fake_msg = FakeMessaging(now=T0 + timedelta(minutes=6))
    fake_msg.add_group(dm_conv, {"human:u-pres-1", "agent:pa-u-pres-1"}, kind="direct")

    captured_ctx: list[PersonalDmContext] = []

    async def _capture(ctx: PersonalDmContext, _tools: Any) -> PersonalAssistantDecision:
        captured_ctx.append(ctx)
        return PersonalAssistantDecision(
            mode="reply",
            reply_text="It is currently set to 50 participants.",
        )

    fast_settings = settings.model_copy(
        update={
            "dm_coalesce_complete_seconds": 0.0,
            "dm_coalesce_seconds": 0.0,
            "default_timezone": "Asia/Shanghai",
        }
    )
    core_http = httpx.AsyncClient(transport=fake_core.transport)
    core_client = CoreClient(
        core_http,
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    deps = Deps(
        settings=fast_settings,
        session_factory=session_factory,
        core=core_client,
        tokens=AgentTokenCache(core_client.agent_credential),
        http=httpx.AsyncClient(transport=fake_msg.transport),
        gateway=FakeGateway(personal=[_capture]),
        clock=lambda: fake_msg.now,
    )
    consumer = F8Consumer()
    try:
        await consumer.ensure_subscription("pa-u-pres-1", deps)
        fake_msg.post(
            dm_conv,
            "human:u-pres-1",
            "Can you check how many seats are set right now?",
        )
        assert await tick(deps, now=T0 + timedelta(minutes=7), f8_consumer=consumer) == 1
    finally:
        await core_http.aclose()
        await deps.http.aclose()

    assert len(captured_ctx) == 1
    ap = captured_ctx[0].active_proposal
    assert ap is not None
    assert ap.revision == 2
    assert ap.actions[0]["max_participants"] == 50
    assert ap.user_edited_paths == ["actions[0].max_participants"]


def test_compute_edited_action_paths_handles_explicit_null_and_object_list_reorder_removal() -> (
    None
):
    from campusly_ai.proposals.diff import compute_edited_action_paths

    # 1. Explicit-null clear in sparse exclude_unset patch (update_activity.patch)
    base_patch = [
        {
            "type": "update_activity",
            "activity_id": 101,
            "expected_version": "act-1111111111111111",
            "patch": {"max_participants": 50},
        }
    ]
    curr_patch = [
        {
            "type": "update_activity",
            "activity_id": 101,
            "expected_version": "act-1111111111111111",
            "patch": {"max_participants": 50, "description": None},
        }
    ]
    assert compute_edited_action_paths(base_patch, curr_patch) == ["actions[0].patch.description"]

    # 2. Removing the first related_role should NOT falsely report field diffs on remaining role
    base_roles = [
        {
            "type": "create_activity_bundle",
            "related_roles": [
                {"role_label": "Judges", "max_participants": 5},
                {"role_label": "Audience", "max_participants": 80},
            ],
        }
    ]
    curr_roles = [
        {
            "type": "create_activity_bundle",
            "related_roles": [
                {"role_label": "Audience", "max_participants": 80},
            ],
        }
    ]
    assert compute_edited_action_paths(base_roles, curr_roles) == ["actions[0].related_roles"]

    # 3. Reordering schedule steps with stable step_ref reports list-level reorder cleanly
    step_a = {"type": "schedule_action", "step_ref": "s1", "title": "Publish"}
    step_b = {"type": "schedule_action", "step_ref": "s2", "title": "Notify"}
    assert compute_edited_action_paths([step_a, step_b], [step_b, step_a]) == ["actions"]
    # Adding a second step reports only the added index, not false diffs on s1
    assert compute_edited_action_paths([step_a], [step_a, step_b]) == ["actions[1]"]
