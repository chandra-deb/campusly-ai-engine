"""Tests for Core -> AI V2 HTTP endpoints (/v1/personal-dms/*, /v1/proposals/*) & retention."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.v2_models import (
    HydratedActivity,
    HydratedEntities,
    HydratedSession,
    StudentSearchItem,
    compute_proposal_content_hash,
)
from campusly_ai.db.models import PersonalDm, Proposal, ProposalRevision, Run
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import enqueue_personal_dm_turn
from campusly_ai.execution.retention import sweep_retention
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.proposals.store import create_or_revise_proposal
from campusly_ai.settings import Settings
from campusly_ai.worker import tick
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway
from tests.keys import KeyPair

T0 = datetime(2026, 12, 23, 8, 0, 0, tzinfo=UTC)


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


async def test_personal_dm_register_conflict_cross_table_uniqueness_and_delete(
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
    transport = ASGITransport(app=app)
    dm_conv = uuid4()
    grp_conv = uuid4()

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        # Wrong scope -> 403 + Cache-Control: no-store
        res = await client.put(
            "/v1/personal-dms/u-pres-1",
            headers=_auth_header(core_pair, scope="groups:write"),
            json={"conversation_id": str(dm_conv), "agent_sub": "pa-u-pres-1"},
        )
        assert res.status_code == 403
        assert res.headers.get("cache-control") == "no-store"

        # Mismatched agent_sub != pa-{user_id} -> 422 + no-store
        res = await client.put(
            "/v1/personal-dms/u-pres-1",
            headers=_auth_header(core_pair, scope="personal_dms:write"),
            json={"conversation_id": str(dm_conv), "agent_sub": "pa-someone-else"},
        )
        assert res.status_code == 422
        assert res.headers.get("cache-control") == "no-store"

        # Extra field rejected (extra="forbid") -> 422
        res = await client.put(
            "/v1/personal-dms/u-pres-1",
            headers=_auth_header(core_pair, scope="personal_dms:write"),
            json={"conversation_id": str(dm_conv), "agent_sub": "pa-u-pres-1", "extra": 1},
        )
        assert res.status_code == 422

        # Register Personal DM -> 204 + idempotent replay -> 204
        for _ in range(2):
            res = await client.put(
                "/v1/personal-dms/u-pres-1",
                headers=_auth_header(core_pair, scope="personal_dms:write"),
                json={"conversation_id": str(dm_conv), "agent_sub": "pa-u-pres-1"},
            )
            assert res.status_code == 204
            assert res.headers.get("cache-control") == "no-store"

        # Different conversation_id for same user -> 409 personal_dm_conflict
        res = await client.put(
            "/v1/personal-dms/u-pres-1",
            headers=_auth_header(core_pair, scope="personal_dms:write"),
            json={"conversation_id": str(uuid4()), "agent_sub": "pa-u-pres-1"},
        )
        assert res.status_code == 409
        assert res.json()["error"] == "personal_dm_conflict"

        # Same conversation_id for another user -> 409 personal_dm_conflict
        res = await client.put(
            "/v1/personal-dms/u-pres-2",
            headers=_auth_header(core_pair, scope="personal_dms:write"),
            json={"conversation_id": str(dm_conv), "agent_sub": "pa-u-pres-2"},
        )
        assert res.status_code == 409

        # Cross-table uniqueness: registering a Group with Personal DM's conversation_id -> 409!
        res = await client.put(
            "/v1/groups/grp-collision",
            headers=_auth_header(core_pair, scope="groups:write"),
            json={
                "org_id": "org-12",
                "conversation_id": str(dm_conv),
                "agent_sub": "org-12-assistant",
            },
        )
        assert res.status_code == 409
        assert res.json()["error"] == "group_conflict"

        # Reverse direction: Group first, then Personal DM with same conversation_id -> 409!
        res = await client.put(
            "/v1/groups/grp-ok",
            headers=_auth_header(core_pair, scope="groups:write"),
            json={
                "org_id": "org-12",
                "conversation_id": str(grp_conv),
                "agent_sub": "org-12-assistant",
            },
        )
        assert res.status_code == 204

        res = await client.put(
            "/v1/personal-dms/u-pres-3",
            headers=_auth_header(core_pair, scope="personal_dms:write"),
            json={"conversation_id": str(grp_conv), "agent_sub": "pa-u-pres-3"},
        )
        assert res.status_code == 409
        assert res.json()["error"] == "personal_dm_conflict"

        # Seed open proposal and pending DM run for u-pres-1, then DELETE DM
        async with session_factory() as session:
            async with session.begin():
                prop, _, _ = await create_or_revise_proposal(
                    session,
                    owner_user_id="u-pres-1",
                    conversation_id=dm_conv,
                    org_id=12,
                    org_name="CESS",
                    actions=[
                        {
                            "type": "activate_attendance_window",
                            "activity_id": 101,
                            "window_id": 701,
                        }
                    ],
                    allowed_variants=["execute"],
                    preferred_variant="execute",
                    publish_blockers=[],
                    warnings=[],
                    expected_versions={},
                    hydrated_entities=HydratedEntities(),
                    kind="activate_attendance_window",
                    title="Activate window",
                    summary="Activate window 1",
                    mode="propose",
                    now=T0,
                )
                prop_id = prop.id
                await enqueue_personal_dm_turn(
                    session,
                    "u-pres-1",
                    ChatMessage(
                        id=uuid4(),
                        seq=1,
                        sender="human:u-pres-1",
                        text="Hello",
                        created_at=T0,
                    ),
                    now=T0,
                    coalesce_seconds=10,
                )

        # Idempotent DELETE cancels open proposals + removes DM & pending runs
        for _ in range(2):
            res = await client.delete(
                "/v1/personal-dms/u-pres-1",
                headers=_auth_header(core_pair, scope="personal_dms:write"),
            )
            assert res.status_code == 204
            assert res.headers.get("cache-control") == "no-store"

        async with session_factory() as session:
            dm_row = (
                await session.execute(select(PersonalDm).where(PersonalDm.user_id == "u-pres-1"))
            ).scalar_one_or_none()
            prop_row = (
                await session.execute(select(Proposal).where(Proposal.id == prop_id))
            ).scalar_one()
            dm_runs = list(
                (await session.execute(select(Run).where(Run.personal_dm_user_id == "u-pres-1")))
                .scalars()
                .all()
            )
        assert dm_row is None
        assert prop_row.status == "cancelled"
        assert dm_runs == []


async def test_proposals_lifecycle_owner_isolation_double_tap_revert_finalize_and_confirmation(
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
    transport = ASGITransport(app=app)
    dm_conv = uuid4()

    # Register Personal DM and seed r1 -> r2 proposal
    actions_r1 = [
        {
            "type": "create_activity_bundle",
            "title": "Python Workshop",
            "activity_type": "WORKSHOP",
            "entry_mode": "REGISTERED",
            "max_participants": 50,
            "has_waitlist": False,
            "priority_departments": [],
            "priority_academic_levels": [],
            "requires_approval": False,
            "questionnaire_schema": {},
            "questionnaire_questions": [],
            "reviewer_emails": [],
            "sessions": [],
            "create_group": True,
        }
    ]
    actions_r2 = [
        {
            **actions_r1[0],
            "max_participants": 60,
            "sessions": [
                {
                    "session_date": "2026-12-26",
                    "start_time": "2026-12-26T06:00:00Z",
                    "end_time": "2026-12-26T09:00:00Z",
                    "location": "B201",
                }
            ],
        }
    ]

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(user_id="u-pres-1", conversation_id=dm_conv, agent_sub="pa-u-pres-1")
            )
            prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=12,
                org_name="CESS",
                actions=actions_r1,
                allowed_variants=["draft"],
                preferred_variant="draft",
                publish_blockers=["Add at least one session to publish"],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="create_activity_bundle",
                title="Create Python Workshop",
                summary="No sessions yet",
                mode="propose",
                now=T0,
            )
            prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=12,
                org_name="CESS",
                actions=actions_r2,
                allowed_variants=["publish", "draft"],
                preferred_variant="publish",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="create_activity_bundle",
                title="Create Python Workshop",
                summary="1 session · 60 seats",
                mode="revise",
                now=T0 + timedelta(minutes=1),
            )
            prop_id = prop.id

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        # Missing actor_id -> 401 unauthorized + no-store
        res = await client.get(
            f"/v1/proposals/{prop_id}",
            headers=_auth_header(core_pair, scope="proposals:read", actor_id=None),
        )
        assert res.status_code == 401
        assert res.headers.get("cache-control") == "no-store"

        # Foreign actor_id -> 404 proposal_not_found (no existence leak!)
        res = await client.get(
            f"/v1/proposals/{prop_id}",
            headers=_auth_header(core_pair, scope="proposals:read", actor_id="u-other"),
        )
        assert res.status_code == 404

        # Owner GET latest (rev 2) and historical (?revision=1)
        res_r2 = await client.get(
            f"/v1/proposals/{prop_id}",
            headers=_auth_header(core_pair, scope="proposals:read", actor_id="u-pres-1"),
        )
        assert res_r2.status_code == 200
        assert res_r2.headers.get("cache-control") == "no-store"
        body_r2 = res_r2.json()
        assert body_r2["revision"] == 2
        assert body_r2["status"] == "pending_approval"
        assert body_r2["allowed_variants"] == ["publish", "draft"]
        assert any("Max participants: 50 → 60" in c for c in body_r2["changes_from_previous"])

        res_r1 = await client.get(
            f"/v1/proposals/{prop_id}?revision=1",
            headers=_auth_header(core_pair, scope="proposals:read", actor_id="u-pres-1"),
        )
        assert res_r1.status_code == 200
        assert res_r1.json()["status"] == "superseded"
        assert res_r1.json()["allowed_variants"] == []

        # begin-decision on superseded rev 1 -> 409 proposal_superseded
        res = await client.post(
            f"/v1/proposals/{prop_id}/begin-decision",
            headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
            json={"revision": 1, "decision": "approve", "variant": "draft"},
        )
        assert res.status_code == 409
        assert res.json()["error"] == "proposal_superseded"

        # begin-decision with disallowed variant ("execute" on create_activity_bundle) -> 409
        res = await client.post(
            f"/v1/proposals/{prop_id}/begin-decision",
            headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
            json={"revision": 2, "decision": "approve", "variant": "execute"},
        )
        assert res.status_code == 409
        assert res.json()["error"] == "invalid_variant"

        # Concurrent double-tap begin-decision -> exactly ONE 200 (executing) and ONE 409!
        r_a, r_b = await asyncio.gather(
            client.post(
                f"/v1/proposals/{prop_id}/begin-decision",
                headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
                json={"revision": 2, "decision": "approve", "variant": "publish"},
            ),
            client.post(
                f"/v1/proposals/{prop_id}/begin-decision",
                headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
                json={"revision": 2, "decision": "approve", "variant": "publish"},
            ),
        )
        statuses = sorted([r_a.status_code, r_b.status_code])
        assert statuses == [200, 409]
        winner = r_a if r_a.status_code == 200 else r_b
        loser = r_b if r_a.status_code == 200 else r_a
        assert loser.json()["error"] == "proposal_executing"
        begin_body = winner.json()
        expected_hash = compute_proposal_content_hash(
            proposal_id=prop_id,
            revision=2,
            org_id=12,
            variant="publish",
            actions=actions_r2,
        )
        assert begin_body["content_hash"] == expected_hash
        assert begin_body["status"] == "executing"

        # Transient pre-commit failure -> revert_to_pending returns executing -> pending_approval
        res_rev = await client.post(
            f"/v1/proposals/{prop_id}/finalize-decision",
            headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
            json={
                "revision": 2,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": expected_hash,
                "execution_status": "failed",
                "execution_result": None,
                "error": {"code": "transient_error", "message": "DB busy"},
                "revert_to_pending": True,
            },
        )
        assert res_rev.status_code == 200
        assert res_rev.json()["status"] == "pending_approval"

        # No failure confirmation run enqueued on revert_to_pending!
        async with session_factory() as session:
            conf_runs = list(
                (await session.execute(select(Run).where(Run.kind == "personal_dm_confirmation")))
                .scalars()
                .all()
            )
        assert conf_runs == []

        # Retry approve -> finalize-decision (idempotent replay with same receipt_id!)
        res_begin2 = await client.post(
            f"/v1/proposals/{prop_id}/begin-decision",
            headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
            json={"revision": 2, "decision": "approve", "variant": "publish"},
        )
        assert res_begin2.status_code == 200

        receipt_id = uuid4()
        finalize_payload = {
            "revision": 2,
            "decision": "approve",
            "variant": "publish",
            "receipt_id": str(receipt_id),
            "content_hash": expected_hash,
            "execution_status": "succeeded",
            "execution_result": {
                "summary": "Created and published Python Workshop (1 session).",
                "activity_id": 105,
                "activity_status": "PUBLISHED",
                "created_session_ids": [601],
                "created_window_ids": [],
                "assigned_volunteer_student_ids": [],
                "group_conversation_id": None,
            },
            "error": None,
            "revert_to_pending": False,
        }
        for _ in range(2):
            res_fin = await client.post(
                f"/v1/proposals/{prop_id}/finalize-decision",
                headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
                json=finalize_payload,
            )
            assert res_fin.status_code == 200
            assert res_fin.json()["status"] == "executed"
            assert res_fin.json()["execution_result"]["activity_id"] == 105

        # Different receipt_id replay -> 409 proposal_already_decided
        res_dup = await client.post(
            f"/v1/proposals/{prop_id}/finalize-decision",
            headers=_auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1"),
            json={**finalize_payload, "receipt_id": str(uuid4())},
        )
        assert res_dup.status_code == 409
        assert res_dup.json()["error"] == "proposal_already_decided"

        # Worker delivers concise DM confirmation reply with proposalId & activityId!
        fake_msg = FakeMessaging(now=T0 + timedelta(minutes=2))
        fake_msg.add_group(dm_conv, {"human:u-pres-1", "agent:pa-u-pres-1"}, kind="direct")
        fake_core = FakeCore(now=T0 + timedelta(minutes=2))
        deps = Deps(
            settings=settings.model_copy(update={"intake_transport": "poll"}),
            session_factory=session_factory,
            core=CoreClient(
                httpx.AsyncClient(transport=fake_core.transport),
                "http://core.test",
                lambda scopes: " ".join(scopes),
            ),
            tokens=AgentTokenCache(
                CoreClient(
                    httpx.AsyncClient(transport=fake_core.transport),
                    "http://core.test",
                    lambda scopes: " ".join(scopes),
                ).agent_credential
            ),
            http=httpx.AsyncClient(transport=fake_msg.transport),
            gateway=FakeGateway(),
            clock=lambda: T0 + timedelta(minutes=2),
        )
        assert await tick(deps, now=T0 + timedelta(minutes=2)) == 1
        sent_msgs = fake_msg.messages(dm_conv)
        assert len(sent_msgs) == 1
        assert sent_msgs[0].metadata is not None
        assert sent_msgs[0].metadata["v"] == 2
        assert sent_msgs[0].metadata["kind"] == "reply"
        assert sent_msgs[0].metadata["headline"] == "Done"
        assert sent_msgs[0].metadata["activityId"] == 105
        assert sent_msgs[0].metadata["proposalId"] == str(prop_id)

        # Metrics endpoint exposes low-cardinality V2 counters with zero user/conversation labels!
        metrics_res = await client.get("/metrics")
        assert metrics_res.status_code == 200
        text_out = metrics_res.text
        assert "campusly_ai_proposals_created_total" in text_out
        assert "campusly_ai_proposals_executed_total" in text_out
        assert "campusly_ai_personal_dm_runs_completed_total" in text_out
        assert "u-pres-1" not in text_out
        assert str(dm_conv) not in text_out


async def test_lazy_ttl_expiry_and_proposal_retention_sweep(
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
    transport = ASGITransport(app=app)
    dm_conv = uuid4()

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(user_id="u-pres-1", conversation_id=dm_conv, agent_sub="pa-u-pres-1")
            )
            prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=12,
                org_name="CESS",
                actions=[
                    {
                        "type": "deactivate_attendance_window",
                        "activity_id": 101,
                        "window_id": 701,
                    }
                ],
                allowed_variants=["execute"],
                preferred_variant="execute",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="deactivate_attendance_window",
                title="Close window",
                summary="Close window 1",
                mode="propose",
                ttl_hours=24,
                now=T0,
            )
            prop_id = prop.id

    # Advance clock past 24h TTL -> begin-decision returns 409 proposal_expired & persists it!
    clock_now[0] = T0 + timedelta(hours=25)
    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        res = await client.post(
            f"/v1/proposals/{prop_id}/begin-decision",
            headers=_auth_header(
                core_pair, scope="proposals:write", actor_id="u-pres-1", now=clock_now[0]
            ),
            json={"revision": 1, "decision": "approve", "variant": "execute"},
        )
        assert res.status_code == 409
        assert res.json()["error"] == "proposal_expired"

        res_get = await client.get(
            f"/v1/proposals/{prop_id}",
            headers=_auth_header(
                core_pair, scope="proposals:read", actor_id="u-pres-1", now=clock_now[0]
            ),
        )
        assert res_get.status_code == 200
        assert res_get.json()["status"] == "expired"

    # Retention sweep deletes expired proposal past retention window (and cascades revisions)!
    sweep_time = T0 + timedelta(days=35)
    summary = await sweep_retention(
        session_factory,
        now=sweep_time,
        processed_events_retention_days=14,
        terminal_runs_retention_days=14,
        proposals_retention_days=30,
    )
    assert summary.proposals_deleted == 1

    async with session_factory() as session:
        remaining = (
            await session.execute(select(Proposal).where(Proposal.id == prop_id))
        ).scalar_one_or_none()
    assert remaining is None


async def test_finalize_decision_state_machine_hardening_and_stale_executing_reclaim(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    """Verify finalize-decision guards stale revisions/variants/status pairs & executing reclaim."""
    from campusly_ai.db.models import ProposalRevision

    core_pair, _ = core_keypair
    clock_now = [T0]
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    transport = ASGITransport(app=app)
    dm_conv = uuid4()

    actions_r1 = [
        {
            "type": "create_activity_bundle",
            "title": "Workshop R1",
            "activity_type": "WORKSHOP",
            "entry_mode": "REGISTERED",
            "max_participants": 40,
            "has_waitlist": False,
            "priority_departments": [],
            "priority_academic_levels": [],
            "requires_approval": False,
            "questionnaire_schema": {},
            "questionnaire_questions": [],
            "reviewer_emails": [],
            "sessions": [],
            "create_group": True,
        }
    ]
    actions_r2 = [
        {
            **actions_r1[0],
            "title": "Workshop R2",
            "sessions": [
                {
                    "session_date": "2026-12-26",
                    "start_time": "2026-12-26T06:00:00Z",
                    "end_time": "2026-12-26T09:00:00Z",
                    "location": "B201",
                }
            ],
        }
    ]

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(user_id="u-pres-1", conversation_id=dm_conv, agent_sub="pa-u-pres-1")
            )
            prop1, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=12,
                org_name="CESS",
                actions=actions_r1,
                allowed_variants=["draft"],
                preferred_variant="draft",
                publish_blockers=["Add a session"],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="create_activity_bundle",
                title="Create Workshop R1",
                summary="No sessions",
                mode="propose",
                now=T0,
            )
            prop1, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=12,
                org_name="CESS",
                actions=actions_r2,
                allowed_variants=["publish", "draft"],
                preferred_variant="publish",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=HydratedEntities(),
                kind="create_activity_bundle",
                title="Create Workshop R2",
                summary="1 session",
                mode="revise",
                now=T0 + timedelta(seconds=10),
            )
            prop1_id = prop1.id

    h_r1_draft = compute_proposal_content_hash(
        proposal_id=prop1_id, revision=1, org_id=12, variant="draft", actions=actions_r1
    )
    h_r1_pub = compute_proposal_content_hash(
        proposal_id=prop1_id, revision=1, org_id=12, variant="publish", actions=actions_r1
    )
    h_r2_pub = compute_proposal_content_hash(
        proposal_id=prop1_id, revision=2, org_id=12, variant="publish", actions=actions_r2
    )
    h_r2_draft = compute_proposal_content_hash(
        proposal_id=prop1_id, revision=2, org_id=12, variant="draft", actions=actions_r2
    )

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        hdr = _auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1")
        hdr_read = _auth_header(core_pair, scope="proposals:read", actor_id="u-pres-1")

        # 1. Inconsistent (decision, execution_status, variant) rejected with 422
        for bad_payload in (
            {
                "revision": 2,
                "decision": "cancel",
                "variant": None,
                "receipt_id": str(uuid4()),
                "content_hash": h_r2_pub,
                "execution_status": "succeeded",
            },
            {
                "revision": 2,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": h_r2_pub,
                "execution_status": "cancelled",
            },
            {
                "revision": 2,
                "decision": "cancel",
                "variant": None,
                "receipt_id": str(uuid4()),
                "content_hash": h_r2_pub,
                "execution_status": "failed",
                "revert_to_pending": True,
            },
        ):
            res = await client.post(
                f"/v1/proposals/{prop1_id}/finalize-decision",
                headers=hdr,
                json=bad_payload,
            )
            assert res.status_code == 422

        # 2. Stale revision=1 with execution_status="failed" MUST NOT kill active r2!
        res = await client.post(
            f"/v1/proposals/{prop1_id}/finalize-decision",
            headers=hdr,
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "draft",
                "receipt_id": str(uuid4()),
                "content_hash": h_r1_draft,
                "execution_status": "failed",
                "error": {"code": "stale_activity", "message": "stale"},
            },
        )
        assert res.status_code == 409
        assert res.json()["error"] == "proposal_superseded"
        res_get = await client.get(f"/v1/proposals/{prop1_id}", headers=hdr_read)
        assert res_get.json()["status"] == "pending_approval"
        assert res_get.json()["revision"] == 2

        # 3. Disallowed variant ("publish" on draft-only r1) rejected with 409 invalid_variant!
        res = await client.post(
            f"/v1/proposals/{prop1_id}/finalize-decision",
            headers=hdr,
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": h_r1_pub,
                "execution_status": "succeeded",
                "execution_result": {"summary": "Escalated!"},
            },
        )
        assert res.status_code == 409
        assert res.json()["error"] == "invalid_variant"

        # 4. Lock r2 with variant="draft" -> finalize or revert with "publish" MUST be 409!
        res_b = await client.post(
            f"/v1/proposals/{prop1_id}/begin-decision",
            headers=hdr,
            json={"revision": 2, "decision": "approve", "variant": "draft"},
        )
        assert res_b.status_code == 200

        res_esc = await client.post(
            f"/v1/proposals/{prop1_id}/finalize-decision",
            headers=hdr,
            json={
                "revision": 2,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": h_r2_pub,
                "execution_status": "succeeded",
                "execution_result": {"summary": "Wrong variant"},
            },
        )
        assert res_esc.status_code == 409
        assert res_esc.json()["error"] == "invalid_variant"

        res_rev_bad = await client.post(
            f"/v1/proposals/{prop1_id}/finalize-decision",
            headers=hdr,
            json={
                "revision": 2,
                "decision": "approve",
                "variant": "publish",
                "receipt_id": str(uuid4()),
                "content_hash": h_r2_pub,
                "execution_status": "failed",
                "revert_to_pending": True,
            },
        )
        assert res_rev_bad.status_code == 409
        assert res_rev_bad.json()["error"] == "invalid_variant"

        # 5. Stale executing timeout reclaims stuck proposal back to pending_approval!
        summary = await sweep_retention(
            session_factory,
            now=T0 + timedelta(minutes=10),
            processed_events_retention_days=14,
            terminal_runs_retention_days=14,
            proposals_retention_days=30,
            executing_timeout_seconds=300,
        )
        assert summary.proposals_executing_reclaimed == 1
        assert summary.proposals_expired == 0

        res_get2 = await client.get(f"/v1/proposals/{prop1_id}", headers=hdr_read)
        assert res_get2.json()["status"] == "pending_approval"

        # 6. Crash reconciliation: Core committed r1 ("draft") before r2 was drafted -> aligns
        # current_revision=1, supersedes r2, and supports idempotent replay!
        reconcile_receipt = uuid4()
        reconcile_body = {
            "revision": 1,
            "decision": "approve",
            "variant": "draft",
            "receipt_id": str(reconcile_receipt),
            "content_hash": h_r1_draft,
            "execution_status": "succeeded",
            "execution_result": {"summary": "Saved Workshop R1 as draft.", "activity_id": 201},
        }
        for _ in range(2):
            res_rec = await client.post(
                f"/v1/proposals/{prop1_id}/finalize-decision",
                headers=hdr,
                json=reconcile_body,
            )
            assert res_rec.status_code == 200
            assert res_rec.json()["status"] == "executed"
            assert res_rec.json()["revision"] == 1
            assert res_rec.json()["title"] == "Create Workshop R1"

        async with session_factory() as session:
            rev2_row = (
                await session.execute(
                    select(ProposalRevision).where(
                        ProposalRevision.proposal_id == prop1_id,
                        ProposalRevision.revision == 2,
                    )
                )
            ).scalar_one()
        assert rev2_row.status == "superseded"

        # 7. Superseded whole proposal & expired proposal both reject execution_status="failed"
        async with session_factory() as session:
            async with session.begin():
                sup_p, _, _ = await create_or_revise_proposal(
                    session,
                    owner_user_id="u-pres-1",
                    conversation_id=dm_conv,
                    org_id=12,
                    org_name="CESS",
                    actions=actions_r2,
                    allowed_variants=["publish", "draft"],
                    preferred_variant="publish",
                    publish_blockers=[],
                    warnings=[],
                    expected_versions={},
                    hydrated_entities=HydratedEntities(),
                    kind="create_activity_bundle",
                    title="Old Proposal",
                    summary="1 session",
                    mode="propose",
                    now=T0 + timedelta(minutes=11),
                )
                exp_p, _, _ = await create_or_revise_proposal(
                    session,
                    owner_user_id="u-pres-1",
                    conversation_id=dm_conv,
                    org_id=12,
                    org_name="CESS",
                    actions=actions_r2,
                    allowed_variants=["publish", "draft"],
                    preferred_variant="publish",
                    publish_blockers=[],
                    warnings=[],
                    expected_versions={},
                    hydrated_entities=HydratedEntities(),
                    kind="create_activity_bundle",
                    title="New Proposal",
                    summary="1 session",
                    mode="propose",
                    ttl_hours=1,
                    now=T0 + timedelta(minutes=12),
                )
                sup_pid, exp_pid = sup_p.id, exp_p.id

        # Superseded whole proposal rejects failed finalize with 409 proposal_superseded
        res_sup = await client.post(
            f"/v1/proposals/{sup_pid}/finalize-decision",
            headers=hdr,
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "draft",
                "receipt_id": str(uuid4()),
                "content_hash": h_r2_draft,
                "execution_status": "failed",
                "error": {"code": "err", "message": "failed"},
            },
        )
        assert res_sup.status_code == 409
        assert res_sup.json()["error"] == "proposal_superseded"

        # Stuck executing past BOTH executing_timeout and expires_at transitions to expired
        clock_now[0] = T0 + timedelta(minutes=13)
        res_exp_begin = await client.post(
            f"/v1/proposals/{exp_pid}/begin-decision",
            headers=_auth_header(
                core_pair,
                scope="proposals:write",
                actor_id="u-pres-1",
                now=clock_now[0],
            ),
            json={"revision": 1, "decision": "approve", "variant": "draft"},
        )
        assert res_exp_begin.status_code == 200

        clock_now[0] = T0 + timedelta(hours=2)
        summary_exp = await sweep_retention(
            session_factory,
            now=clock_now[0],
            processed_events_retention_days=14,
            terminal_runs_retention_days=14,
            proposals_retention_days=30,
            executing_timeout_seconds=300,
        )
        assert summary_exp.proposals_executing_reclaimed == 1
        assert summary_exp.proposals_expired == 1

        res_exp_fail = await client.post(
            f"/v1/proposals/{exp_pid}/finalize-decision",
            headers=_auth_header(
                core_pair, scope="proposals:write", actor_id="u-pres-1", now=clock_now[0]
            ),
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "draft",
                "receipt_id": str(uuid4()),
                "content_hash": h_r2_draft,
                "execution_status": "failed",
                "error": {"code": "err", "message": "late fail"},
            },
        )
        assert res_exp_fail.status_code == 409
        assert res_exp_fail.json()["error"] == "proposal_expired"


async def test_proposal_detail_and_finalize_emit_revision_hydrated_entities(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    core_pair, _ = core_keypair
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: T0,
    )
    transport = ASGITransport(app=app)
    dm_conv = uuid4()

    act_hydrated = HydratedActivity(id=101, title="Code Sprint 2026", status="PUBLISHED")
    sess_hydrated = HydratedSession(
        id=501,
        activity_id=101,
        session_number=1,
        session_date=date(2026, 12, 23),
        start_time=datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC),
        end_time=datetime(2026, 12, 23, 9, 0, 0, tzinfo=UTC),
        location="Engineering Hall B201",
    )
    stu_rahim = StudentSearchItem(
        student_id=88,
        university_id="STU-2023-0012",
        name="Rahim Ahmed",
        department="CST",
        year=3,
    )
    stu_sara = StudentSearchItem(
        student_id=92,
        university_id="STU-2023-0041",
        name="Sara Khan",
        department="AI",
        year=2,
    )
    hydrated_r1 = HydratedEntities(
        activities=[act_hydrated],
        sessions=[sess_hydrated],
        students=[stu_rahim],
    )
    hydrated_r2 = HydratedEntities(
        activities=[act_hydrated],
        sessions=[sess_hydrated],
        students=[stu_rahim, stu_sara],
    )
    actions_r1 = [
        {
            "type": "create_attendance_window",
            "activity_id": 101,
            "session_id": 501,
            "attendance_mode": "VOLUNTEER",
            "is_live": True,
            "duration_minutes": 30,
        },
        {
            "type": "assign_session_volunteers",
            "activity_id": 101,
            "session_id": 501,
            "student_ids": [88],
        },
    ]
    actions_r2 = [
        actions_r1[0],
        {
            "type": "assign_session_volunteers",
            "activity_id": 101,
            "session_id": 501,
            "student_ids": [88, 92],
        },
    ]

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(user_id="u-pres-1", conversation_id=dm_conv, agent_sub="pa-u-pres-1")
            )
            prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=12,
                org_name="CESS",
                actions=actions_r1,
                allowed_variants=["execute"],
                preferred_variant="execute",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=hydrated_r1,
                kind="create_attendance_window",
                title="Set up volunteer attendance",
                summary="Live · 30 min · 1 volunteer",
                mode="propose",
                now=T0,
            )
            prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=dm_conv,
                org_id=12,
                org_name="CESS",
                actions=actions_r2,
                allowed_variants=["execute"],
                preferred_variant="execute",
                publish_blockers=[],
                warnings=[],
                expected_versions={},
                hydrated_entities=hydrated_r2,
                kind="create_attendance_window",
                title="Set up volunteer attendance",
                summary="Live · 30 min · 2 volunteers",
                mode="revise",
                now=T0 + timedelta(minutes=1),
            )
            prop_id = prop.id

    hdr_read = _auth_header(core_pair, scope="proposals:read", actor_id="u-pres-1")
    hdr_write = _auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1")

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        # Latest (r2) exposes r2 hydrated_entities verbatim
        res_r2 = await client.get(f"/v1/proposals/{prop_id}", headers=hdr_read)
        assert res_r2.status_code == 200
        assert res_r2.json()["hydrated_entities"] == hydrated_r2.model_dump(mode="json")

        # Historical (?revision=1) preserves r1's point-in-time snapshot
        res_r1 = await client.get(f"/v1/proposals/{prop_id}?revision=1", headers=hdr_read)
        assert res_r1.status_code == 200
        assert res_r1.json()["hydrated_entities"] == hydrated_r1.model_dump(mode="json")

        # begin-decision + finalize-decision preserves hydrated_entities in 200 response
        res_begin = await client.post(
            f"/v1/proposals/{prop_id}/begin-decision",
            headers=hdr_write,
            json={"revision": 2, "decision": "approve", "variant": "execute"},
        )
        assert res_begin.status_code == 200
        res_fin = await client.post(
            f"/v1/proposals/{prop_id}/finalize-decision",
            headers=hdr_write,
            json={
                "revision": 2,
                "decision": "approve",
                "variant": "execute",
                "receipt_id": str(uuid4()),
                "content_hash": res_begin.json()["content_hash"],
                "execution_status": "succeeded",
                "execution_result": {
                    "summary": "Opened window and assigned 2 volunteers.",
                    "activity_id": 101,
                    "activity_status": "PUBLISHED",
                    "created_session_ids": [],
                    "created_window_ids": [701],
                    "assigned_volunteer_student_ids": [88, 92],
                    "group_conversation_id": None,
                },
            },
        )
        assert res_fin.status_code == 200
        assert res_fin.json()["hydrated_entities"] == hydrated_r2.model_dump(mode="json")

        # Empty {} and malformed JSONB degrade gracefully to empty HydratedEntities (no 500)
        async with session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(ProposalRevision)
                    .where(
                        ProposalRevision.proposal_id == prop_id,
                        ProposalRevision.revision == 1,
                    )
                    .values(hydrated_entities={})
                )
                await session.execute(
                    update(ProposalRevision)
                    .where(
                        ProposalRevision.proposal_id == prop_id,
                        ProposalRevision.revision == 2,
                    )
                    .values(hydrated_entities={"students": [{"unexpected": "corrupt"}]})
                )

        empty_expected = {
            "activities": [],
            "sessions": [],
            "students": [],
            "groups": [],
            "escalations": [],
            "knowledge_items": [],
            "org_members": [],
            "presets": [],
            "scheduled_actions": [],
        }
        monkeypatch.setattr(
            logging.getLogger("campusly_ai.proposals.store"),
            "disabled",
            False,
        )
        with caplog.at_level(logging.WARNING, logger="campusly_ai.proposals.store"):
            res_empty = await client.get(f"/v1/proposals/{prop_id}?revision=1", headers=hdr_read)
            assert res_empty.status_code == 200
            assert res_empty.json()["hydrated_entities"] == empty_expected
            assert "invalid_proposal_hydrated_entities" not in caplog.text

            res_corrupt = await client.get(f"/v1/proposals/{prop_id}", headers=hdr_read)
            assert res_corrupt.status_code == 200
            assert res_corrupt.json()["hydrated_entities"] == empty_expected
            assert (
                f"invalid_proposal_hydrated_entities proposal_id={prop_id} revision=2"
                in caplog.text
            )
