"""Comprehensive V3-M2a tests: 3-layer guard, idempotent APIs, handoffs, dual-DM & tools."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import jwt
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.leader_run import run_leader_statement
from campusly_ai.agents.personal_dm_run import _ScopedPersonalTools
from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.models import GroupContext, Leader
from campusly_ai.core.v2_models import (
    HydratedActivity,
    HydratedEntities,
    OrganizerContext,
    OrganizerOrgContext,
    OrgGroupSummaryOut,
    OrgMemberListOut,
    OrgPowerAuditOut,
    PowerCatalogOut,
    UpdateGroupKnowledgeAction,
    canonicalize_v2_actions,
    compute_proposal_content_hash,
    serialize_v2_action,
)
from campusly_ai.db.models import Escalation, Group, KnowledgeItem, PersonalDm, Proposal, Run
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import Lease
from campusly_ai.intake.handler import ingest_messages
from campusly_ai.intake.triggers import classify
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.proposals.store import create_or_revise_proposal
from campusly_ai.settings import Settings
from campusly_ai.worker import tick
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway
from tests.keys import KeyPair

T0 = datetime(2026, 12, 26, 8, 0, 0, tzinfo=UTC)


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


async def test_three_layer_org_notice_and_skip_knowledge_guard(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    """Verify all 3 V1 guard layers ignore org_notice & skipKnowledgeExtraction messages."""
    leaders = {"u-leader-1"}

    notice_msg = ChatMessage(
        id=uuid4(),
        seq=10,
        sender="human:u-leader-1",
        text="**Venue Change**\n\nMoved to Hall B201?",
        reply_to_seq=5,
        metadata={"v": 1, "kind": "org_notice", "skipKnowledgeExtraction": True},
        created_at=T0,
    )
    skip_only_msg = ChatMessage(
        id=uuid4(),
        seq=11,
        sender="human:u-leader-1",
        text="Official reply: Bring your laptop!",
        reply_to_seq=5,
        metadata={"v": 1, "kind": "escalation_reply", "skipKnowledgeExtraction": True},
        created_at=T0,
    )

    # Layer 1: intake/triggers.py:classify
    assert not classify(
        notice_msg,
        agent_sender=f"agent:{sample_group.agent_sub}",
        leader_subs=frozenset(leaders),
        activity_titles=[],
    ).triggers
    assert not classify(
        skip_only_msg,
        agent_sender=f"agent:{sample_group.agent_sub}",
        leader_subs=frozenset(leaders),
        activity_titles=[],
    ).triggers

    # Seed open escalation on seq=5 so Layer 2 & Layer 3 must NOT close it!
    async with session_factory() as session:
        async with session.begin():
            esc = Escalation(
                group_id=sample_group.id,
                kind="question",
                message_id=uuid4(),
                message_seq=5,
                asker_sub="u-student-1",
                topic="Laptop",
                status="open",
            )
            session.add(esc)
            await session.flush()
            esc_id = esc.id

    # Layer 2: intake/handler.py:ingest_messages
    core = FakeCore()
    core.add_group(
        GroupContext(
            group_id=sample_group.id,
            org_id=sample_group.org_id,
            conversation_id=sample_group.conversation_id,
            leaders=[Leader(sub="u-leader-1", name="Leader")],
            activity_ids=[],
        )
    )
    messaging = FakeMessaging()
    gateway = FakeGateway()
    now = [T0]
    deps = _make_deps(settings, session_factory, core, messaging, gateway, now=now)

    processed = await ingest_messages(
        sample_group.id,
        [notice_msg, skip_only_msg],
        deps,
        now=T0,
    )
    assert processed == 2
    async with session_factory() as session:
        queued_runs = (
            (await session.execute(select(Run).where(Run.group_id == sample_group.id)))
            .scalars()
            .all()
        )
        assert queued_runs == []

    # Layer 3: direct run_leader_statement bypass check
    # (must guard BEFORE close_escalation_by_message_seq)
    synthetic_lease = Lease(
        run_id=999,
        token=uuid4(),
        group_id=sample_group.id,
        kind="leader_statement",
        messages=[notice_msg],
        maybe=False,
        attempts=1,
    )
    await run_leader_statement(synthetic_lease, deps, now=T0)
    assert gateway.received_leader_statements == []

    async with session_factory() as session:
        esc_after = await session.get(Escalation, esc_id)
        assert esc_after is not None
        assert esc_after.status == "open"
        items = (
            (
                await session.execute(
                    select(KnowledgeItem).where(KnowledgeItem.group_id == sample_group.id)
                )
            )
            .scalars()
            .all()
        )
        assert items == []


async def test_idempotent_knowledge_conflict_and_escalation_answer_endpoints(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    """Verify idempotent knowledge POST/PATCH, conflict resolve, GET escalation, and /answer."""
    core_pair, _ = core_keypair
    clock_now = [T0]
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={core_pair.kid: core_pair.public_key},
        clock=lambda: clock_now[0],
    )
    transport = ASGITransport(app=app)

    # Seed a second group in the same org to verify sibling redaction on GET /escalations/{id}.
    sibling_gid = "grp-sibling"
    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id=sibling_gid,
                    org_id=sample_group.org_id,
                    conversation_id=uuid4(),
                    agent_sub="org-sibling-assistant",
                )
            )
            await session.flush()

            k_local = KnowledgeItem(
                org_id=sample_group.org_id,
                group_id=sample_group.id,
                activity_id=101,
                topic="Venue",
                statement="Room A101",
                status="answer",
                source_kind="chat",
                source_message_id=uuid4(),
                source_seq=3,
                author_sub="human:u-l1",
                stated_at=T0,
            )
            k_sib = KnowledgeItem(
                org_id=sample_group.org_id,
                group_id=sibling_gid,
                activity_id=101,
                topic="Venue",
                statement="Room B202",
                status="answer",
                source_kind="chat",
                source_message_id=uuid4(),
                source_seq=77,
                author_sub="human:u-l2",
                stated_at=T0,
            )
            k_loser = KnowledgeItem(
                org_id=sample_group.org_id,
                group_id=sample_group.id,
                activity_id=101,
                topic="Venue",
                statement="Room C303",
                status="answer",
                source_kind="chat",
                source_message_id=uuid4(),
                source_seq=4,
                author_sub="human:u-l1",
                stated_at=T0,
            )
            session.add_all([k_local, k_sib, k_loser])
            await session.flush()

            q_esc = Escalation(
                group_id=sample_group.id,
                kind="question",
                message_id=uuid4(),
                message_seq=42,
                asker_sub="u-student-1",
                topic="Laptops required?",
                status="open",
            )
            c_esc = Escalation(
                group_id=sample_group.id,
                kind="conflict",
                message_id=uuid4(),
                message_seq=43,
                topic="Venue",
                knowledge_item_ids=[k_local.id, k_sib.id, k_loser.id],
                status="open",
            )
            c_rel = Escalation(
                group_id=sample_group.id,
                kind="conflict",
                message_id=uuid4(),
                message_seq=44,
                topic="Venue duplicate",
                knowledge_item_ids=[k_loser.id, k_sib.id],
                status="open",
            )
            session.add_all([q_esc, c_esc, c_rel])
            await session.flush()
            q_id, c_id, c_rel_id, k_local_id = q_esc.id, c_esc.id, c_rel.id, k_local.id

    kw_hdr = _auth_header(core_pair, scope="knowledge:write", actor_id="u-pres-1")
    er_hdr = _auth_header(core_pair, scope="escalations:read", actor_id="u-pres-1")
    ew_hdr = _auth_header(core_pair, scope="escalations:write", actor_id="u-pres-1")

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        # 1. POST /knowledge with client_key -> 201 fresh, 200 idempotent replay; colon rejected 422
        r_bad_ck = await client.post(
            f"/v1/groups/{sample_group.id}/knowledge",
            headers=kw_hdr,
            json={
                "topic": "Bad",
                "statement": "Colon key",
                "author_sub": "human:u-pres-1",
                "client_key": "bad:key",
            },
        )
        assert r_bad_ck.status_code == 422

        r_add_1 = await client.post(
            f"/v1/groups/{sample_group.id}/knowledge",
            headers=kw_hdr,
            json={
                "topic": "Snacks",
                "statement": "Pizza provided",
                "activity_id": 101,
                "author_sub": "human:u-pres-1",
                "client_key": "kb-add-p1-r1-0-grp",
            },
        )
        assert r_add_1.status_code == 201
        assert r_add_1.headers.get("cache-control") == "no-store"
        added_id = r_add_1.json()["id"]

        r_add_2 = await client.post(
            f"/v1/groups/{sample_group.id}/knowledge",
            headers=kw_hdr,
            json={
                "topic": "Snacks",
                "statement": "Pizza provided",
                "activity_id": 101,
                "author_sub": "human:u-pres-1",
                "client_key": "kb-add-p1-r1-0-grp",
            },
        )
        assert r_add_2.status_code == 200
        assert r_add_2.json()["id"] == added_id

        # 2. PATCH /knowledge/{id} with explicit activity_id=None + client_key replay & conflict
        r_upd_1 = await client.patch(
            f"/v1/groups/{sample_group.id}/knowledge/{added_id}",
            headers=kw_hdr,
            json={
                "statement": "Free pizza & drinks",
                "activity_id": None,
                "author_sub": "human:u-pres-1",
                "client_key": "kb-upd-p1-r1-0-item",
            },
        )
        assert r_upd_1.status_code == 200
        assert r_upd_1.headers.get("cache-control") == "no-store"
        assert r_upd_1.json()["item"]["activity_id"] is None
        new_id = r_upd_1.json()["item"]["id"]

        # Crash retry on already-superseded `added_id` with same `client_key` returns 200 OK!
        r_upd_replay = await client.patch(
            f"/v1/groups/{sample_group.id}/knowledge/{added_id}",
            headers=kw_hdr,
            json={
                "statement": "Free pizza & drinks",
                "activity_id": None,
                "author_sub": "human:u-pres-1",
                "client_key": "kb-upd-p1-r1-0-item",
            },
        )
        assert r_upd_replay.status_code == 200
        assert r_upd_replay.json()["item"]["id"] == new_id

        # Reusing another item's client_key fails with 409 client_key_conflict!
        r_upd_conflict = await client.patch(
            f"/v1/groups/{sample_group.id}/knowledge/{new_id}",
            headers=kw_hdr,
            json={
                "statement": "Collision",
                "client_key": "kb-add-p1-r1-0-grp",
            },
        )
        assert r_upd_conflict.status_code == 409
        assert r_upd_conflict.json()["error"] == "client_key_conflict"

        # 3. GET /escalations/{id} for question & conflict (verifying sibling redaction!)
        r_q = await client.get(f"/v1/groups/{sample_group.id}/escalations/{q_id}", headers=er_hdr)
        assert r_q.status_code == 200
        assert r_q.headers.get("cache-control") == "no-store"
        assert r_q.json()["kind"] == "question"
        assert r_q.json()["message_seq"] == 42

        r_c = await client.get(f"/v1/groups/{sample_group.id}/escalations/{c_id}", headers=er_hdr)
        assert r_c.status_code == 200
        c_body = r_c.json()
        assert c_body["kind"] == "conflict"
        sib_entry = next(it for it in c_body["items"] if not it["is_local"])
        assert sib_entry["source_message_id"] is None
        assert sib_entry["source_seq"] is None

        # 4. POST /escalations/{id}/answer (close-first, defaults, idempotency, conflict rejection)
        r_ans_wrong_kind = await client.post(
            f"/v1/groups/{sample_group.id}/escalations/{c_id}/answer",
            headers=ew_hdr,
            json={
                "idempotency_key": "esc-ans-wrong-kind",
                "reply_text": "Should fail on conflict",
            },
        )
        assert r_ans_wrong_kind.status_code == 409
        assert r_ans_wrong_kind.json()["error"] == "escalation_not_question"

        long_reply = "A" * 1200
        r_ans_1 = await client.post(
            f"/v1/groups/{sample_group.id}/escalations/{q_id}/answer",
            headers=ew_hdr,
            json={
                "idempotency_key": "esc-ans-p1-r1-42",
                "reply_text": long_reply,
                "post_reply_to_group": True,
                "save_to_knowledge": True,
                "author_sub": "human:u-pres-1",
            },
        )
        assert r_ans_1.status_code == 200, r_ans_1.text
        assert r_ans_1.headers.get("cache-control") == "no-store"
        ans1 = r_ans_1.json()
        assert ans1["message_seq"] == 42
        assert ans1["closed_reason"] == "answered"
        assert ans1["knowledge_item_id"] is not None

        # Idempotent replay with same key -> 200 OK with same knowledge_item_id!
        r_ans_2 = await client.post(
            f"/v1/groups/{sample_group.id}/escalations/{q_id}/answer",
            headers=ew_hdr,
            json={
                "idempotency_key": "esc-ans-p1-r1-42",
                "reply_text": long_reply,
                "post_reply_to_group": True,
                "save_to_knowledge": True,
                "author_sub": "human:u-pres-1",
            },
        )
        assert r_ans_2.status_code == 200
        assert r_ans_2.json()["knowledge_item_id"] == ans1["knowledge_item_id"]

        # Different key on already-answered escalation -> 409 escalation_not_open
        r_ans_dup = await client.post(
            f"/v1/groups/{sample_group.id}/escalations/{q_id}/answer",
            headers=ew_hdr,
            json={
                "idempotency_key": "esc-ans-different",
                "reply_text": "Different",
            },
        )
        assert r_ans_dup.status_code == 409
        assert r_ans_dup.json()["error"] == "escalation_already_closed"

        # Verify knowledge item saved with defaulted topic & 1000-char truncated statement
        async with session_factory() as session:
            saved_k = await session.get(KnowledgeItem, ans1["knowledge_item_id"])
            assert saved_k is not None
            assert saved_k.topic == "Laptops required?"
            assert len(saved_k.statement) == 1000
            assert saved_k.statement.endswith("…")

        # 5. POST /conflicts/{id}/resolve with idempotency_key -> 200 fresh + 200 replay
        #    (preserving closed_related_conflict_ids and clarification_suggestion verbatim!)
        r_res_1 = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{c_id}/resolve",
            headers=ew_hdr,
            json={
                "action": "choose_item",
                "winning_item_id": k_local_id,
                "idempotency_key": "conf-res-p1-r1-43",
            },
        )
        assert r_res_1.status_code == 200
        res1_json = r_res_1.json()
        assert res1_json["closed_related_conflict_ids"] == [c_rel_id]
        r_res_2 = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{c_id}/resolve",
            headers=ew_hdr,
            json={
                "action": "choose_item",
                "winning_item_id": k_local_id,
                "idempotency_key": "conf-res-p1-r1-43",
            },
        )
        assert r_res_2.status_code == 200
        res2_json = r_res_2.json()
        assert res2_json["closed_related_conflict_ids"] == [c_rel_id]
        assert res2_json["clarification_suggestion"] == res1_json["clarification_suggestion"]


async def test_member_request_concurrency_cap_inbound_card_dual_dm_decline_and_dm_delete(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    """Verify <=5 advisory cap, non-clobbering self draft, inbound card, dual-DM & DM delete."""
    core_pair, _ = core_keypair
    clock_now = [T0]
    app = create_app(
        settings,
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
                        # Verify inbound_card & confirmation are resync-exempt!
                        needs_resync=True,
                    ),
                    PersonalDm(
                        user_id="u-mem-1",
                        conversation_id=mem_conv,
                        agent_sub="pa-u-mem-1",
                    ),
                ]
            )
            # President has an active 'self' draft proposal that MUST remain untouched!
            self_prop, _, _ = await create_or_revise_proposal(
                session,
                owner_user_id="u-pres-1",
                conversation_id=pres_conv,
                org_id=12,
                org_name="CESS",
                kind="publish_activity",
                title="President Own Draft",
                summary="Own draft",
                mode="propose",
                actions=[
                    {
                        "type": "publish_activity",
                        "activity_id": 999,
                        "expected_version": "v1",
                        "create_group": True,
                    }
                ],
                allowed_variants=["execute"],
                preferred_variant="execute",
                publish_blockers=[],
                warnings=[],
                expected_versions={"999": "v1"},
                hydrated_entities=HydratedEntities(),
                source_message_id=uuid4(),
                now=T0,
            )
            self_prop_id = self_prop.id

    def _req_body(src_id: str, act_id: int = 105) -> dict[str, object]:
        return {
            "source_proposal_id": src_id,
            "owner_user_id": "u-pres-1",
            "conversation_id": str(pres_conv),
            "org_id": 12,
            "org_name": "CESS",
            "requested_by_user_id": "u-mem-1",
            "requested_by_name": "Alice Drafter",
            "request_reason": "Ready to publish workshop",
            "kind": "publish_activity",
            "title": f"Publish Workshop {act_id}",
            "summary": f"Alice requested publishing Workshop {act_id}.",
            "actions": [
                {
                    "type": "publish_activity",
                    "activity_id": act_id,
                    "expected_version": "act-v1",
                    "create_group": True,
                }
            ],
            "allowed_variants": ["execute"],
            "preferred_variant": "execute",
            "expected_versions": {str(act_id): "act-v1"},
            "hydrated_entities": HydratedEntities(
                activities=[HydratedActivity(id=act_id, title=f"Workshop {act_id}", status="DRAFT")]
            ).model_dump(mode="json"),
            "warnings": [],
        }

    mem_write = _auth_header(core_pair, scope="proposals:write", actor_id="u-mem-1")
    mem_read = _auth_header(core_pair, scope="proposals:read", actor_id="u-mem-1")
    pres_write = _auth_header(core_pair, scope="proposals:write", actor_id="u-pres-1")
    pres_read = _auth_header(core_pair, scope="proposals:read", actor_id="u-pres-1")
    dm_write = _auth_header(core_pair, scope="personal_dms:write", actor_id="u-pres-1")

    async with AsyncClient(transport=transport, base_url="http://ai.test") as client:
        # 1. actor_mismatch rejected with 403
        r_bad_actor = await client.post(
            "/v1/proposals/member-request",
            headers=pres_write,
            json=_req_body("p1-bad:1"),
        )
        assert r_bad_actor.status_code == 403
        assert r_bad_actor.json()["error"] == "actor_mismatch"

        # 2. Fresh create -> 201, idempotent replay -> 200 with exact same proposal_id!
        p1_approve_uuid = str(uuid4())
        r_c1 = await client.post(
            "/v1/proposals/member-request",
            headers=mem_write,
            json=_req_body(f"{p1_approve_uuid}:1", act_id=105),
        )
        assert r_c1.status_code == 201, r_c1.text
        p2_approve_id = r_c1.json()["proposal_id"]
        assert r_c1.json()["origin"] == "member_request"
        assert r_c1.json()["requested_by_name"] == "Alice Drafter"

        r_c1_replay = await client.post(
            "/v1/proposals/member-request",
            headers=mem_write,
            json=_req_body(f"{p1_approve_uuid}:1", act_id=105),
        )
        assert r_c1_replay.status_code == 200
        assert r_c1_replay.json()["proposal_id"] == p2_approve_id

        # President's own 'self' draft is STILL pending_approval!
        r_self = await client.get(f"/v1/proposals/{self_prop_id}", headers=pres_read)
        assert r_self.status_code == 200
        assert r_self.json()["status"] == "pending_approval"
        assert r_self.json()["origin"] == "self"

        # 3. Concurrent burst of 7 additional requests -> total open capped at 5!
        burst = await asyncio.gather(
            *[
                client.post(
                    "/v1/proposals/member-request",
                    headers=mem_write,
                    json=_req_body(f"p1-burst-{i}:1", act_id=200 + i),
                )
                for i in range(7)
            ]
        )
        created_burst = [r for r in burst if r.status_code == 201]
        capped_burst = [r for r in burst if r.status_code == 409]
        assert len(created_burst) == 4
        assert len(capped_burst) == 3
        assert all(r.json()["error"] == "request_limit_reached" for r in capped_burst)

        r_cnt = await client.get(
            "/v1/proposals/member-requests/open-count",
            headers=mem_read,
            params={"org_id": 12, "requested_by_user_id": "u-mem-1"},
        )
        assert r_cnt.status_code == 200
        assert r_cnt.json() == {
            "org_id": 12,
            "requested_by_user_id": "u-mem-1",
            "open_count": 5,
            "limit": 5,
        }

        # 4. Run Worker ticks: all 5 'personal_dm_inbound_card' runs execute
        #    even when resync_required=True!
        core = FakeCore()
        messaging = FakeMessaging(now=T0)
        messaging.add_group(pres_conv, ["human:u-pres-1", "agent:pa-u-pres-1"], kind="direct")
        messaging.add_group(mem_conv, ["human:u-mem-1", "agent:pa-u-mem-1"], kind="direct")
        gateway = FakeGateway()
        deps = _make_deps(settings, session_factory, core, messaging, gateway, now=clock_now)

        for _ in range(6):
            await tick(deps, now=clock_now[0])

        pres_msgs = messaging._rooms[pres_conv].messages
        assert len(pres_msgs) == 5
        card_meta = pres_msgs[0].metadata
        assert card_meta is not None
        assert card_meta["kind"] == "proposal"
        assert card_meta["origin"] == "member_request"
        assert card_meta["requestedByName"] == "Alice Drafter"
        assert card_meta["proposalId"] == p2_approve_id

        # 5. President APPROVES p2_approve_id with follow_up_suggestions -> Dual-DM confirmations!
        r_begin = await client.post(
            f"/v1/proposals/{p2_approve_id}/begin-decision",
            headers=pres_write,
            json={"revision": 1, "decision": "approve", "variant": "execute"},
        )
        assert r_begin.status_code == 200
        assert r_begin.json()["origin"] == "member_request"
        assert r_begin.json()["requested_by_user_id"] == "u-mem-1"

        r_fin = await client.post(
            f"/v1/proposals/{p2_approve_id}/finalize-decision",
            headers=pres_write,
            json={
                "revision": 1,
                "decision": "approve",
                "variant": "execute",
                "receipt_id": str(uuid4()),
                "content_hash": r_begin.json()["content_hash"],
                "execution_status": "succeeded",
                "execution_result": {
                    "summary": "Published Workshop 105.",
                    "activity_id": 105,
                    "activity_status": "PUBLISHED",
                    "follow_up_suggestions": ["Notify org groups about Workshop 105"],
                },
            },
        )
        assert r_fin.status_code == 200, r_fin.text

        # Run worker ticks for BOTH owner & requester confirmations!
        for _ in range(4):
            await tick(deps, now=clock_now[0])

        owner_conf = messaging._rooms[pres_conv].messages[-1]
        assert owner_conf.metadata is not None
        assert owner_conf.metadata["kind"] == "reply"
        assert owner_conf.metadata["headline"] == "Done"
        assert owner_conf.metadata["suggestions"] == [
            {
                "label": "Notify org groups about Workshop 105",
                "message": "Notify org groups about Workshop 105",
            }
        ]

        mem_conf = messaging._rooms[mem_conv].messages[-1]
        assert mem_conf.metadata is not None
        assert mem_conf.metadata["kind"] == "reply"
        assert mem_conf.metadata["headline"] == "Approved by President"
        # Requester notification MUST reference member's source_proposal_id, NEVER President's p2!
        assert mem_conf.metadata["proposalId"] == p1_approve_uuid
        assert p2_approve_id not in str(mem_conf.metadata)

        # 6. President DECLINES second member_request -> cancel sync notifies requester!
        p2_decline_id = created_burst[0].json()["proposal_id"]
        r_b_dec = await client.post(
            f"/v1/proposals/{p2_decline_id}/begin-decision",
            headers=pres_write,
            json={"revision": 1, "decision": "cancel"},
        )
        assert r_b_dec.status_code == 200
        cancel_hash = compute_proposal_content_hash(
            proposal_id=p2_decline_id,
            revision=1,
            org_id=12,
            variant="cancel",
            actions=r_b_dec.json()["actions"],
        )
        r_f_dec = await client.post(
            f"/v1/proposals/{p2_decline_id}/finalize-decision",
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
        assert r_f_dec.status_code == 200, r_f_dec.text

        for _ in range(3):
            await tick(deps, now=clock_now[0])

        decline_msg = messaging._rooms[mem_conv].messages[-1]
        assert decline_msg.metadata is not None
        assert decline_msg.metadata["headline"] == "Declined by President"
        assert p2_decline_id not in str(decline_msg.metadata)

        # 7. DELETE /v1/personal-dms/u-pres-1 cancels open requests & notifies requester!
        mem_msgs_before_del = len(messaging._rooms[mem_conv].messages)
        r_del_dm = await client.delete("/v1/personal-dms/u-pres-1", headers=dm_write)
        assert r_del_dm.status_code == 204

        for _ in range(5):
            await tick(deps, now=clock_now[0])

        assert len(messaging._rooms[mem_conv].messages) == mem_msgs_before_del + 3
        async with session_factory() as session:
            remaining_open = (
                (
                    await session.execute(
                        select(Proposal).where(
                            Proposal.origin == "member_request",
                            Proposal.status == "pending_approval",
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert remaining_open == []


async def test_update_group_knowledge_c7_hash_and_scoped_personal_tools(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify UpdateGroupKnowledgeAction exclude_unset C7 hashing and strict group_id filtering."""
    gid_allowed = str(uuid4())
    cid_allowed = str(uuid4())
    gid_forbidden = str(uuid4())
    cid_forbidden = str(uuid4())

    # 1. Explicit activity_id=None preserved, unset fields omitted in serialize_v2_action
    act_clear = UpdateGroupKnowledgeAction.model_validate(
        {
            "type": "update_group_knowledge",
            "group_id": gid_allowed,
            "item_id": 42,
            "activity_id": None,
        }
    )
    serialized = serialize_v2_action(act_clear)
    assert serialized == {
        "type": "update_group_knowledge",
        "group_id": gid_allowed,
        "item_id": 42,
        "activity_id": None,
    }
    typed, canonical = canonicalize_v2_actions([serialized])
    assert len(typed) == 1
    assert canonical == [serialized]

    # mixed_execution_bundle rejected!
    with pytest.raises(ValueError, match="mixed_execution_bundle"):
        canonicalize_v2_actions(
            [
                {"type": "remove_org_member", "student_id": 5},
                {"type": "dismiss_group_escalation", "group_id": gid_allowed, "escalation_id": 1},
            ]
        )

    # Unknown power / preset rejected strictly at canonicalize_v2_actions (lockstep with CAMS)!
    with pytest.raises(ValueError, match="Unknown operational power"):
        canonicalize_v2_actions(
            [{"type": "add_org_member", "student_id": 5, "powers": ["nonexistent.power"]}]
        )
    with pytest.raises(ValueError, match="Unknown power preset"):
        canonicalize_v2_actions(
            [{"type": "add_org_member", "student_id": 5, "preset_id": "super_admin_magic"}]
        )

    # CoreClient.validate_proposal converts Core HTTP 422 to ValidateProposalResult(valid=False)
    def _core_422_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": [{"msg": "Value error, Invalid field"}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_core_422_handler)) as mock_http:
        cc = CoreClient(mock_http, "http://core.test", lambda _scopes: "dummy-token")
        val_422 = await cc.validate_proposal(
            12,
            [{"type": "remove_org_member", "student_id": 5}],
            actor_id="u-pres-1",
        )
        assert val_422.valid is False
        assert val_422.errors[0].code == "validation_failed"
        assert "Invalid field" in val_422.errors[0].message

    # 2. Seed local DB groups/escalations/knowledge for BOTH allowed and forbidden org groups
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id=gid_allowed,
                        org_id="12",
                        conversation_id=uuid4(),
                        agent_sub="org-12-a",
                    ),
                    Group(
                        id=gid_forbidden,
                        org_id="12",
                        conversation_id=uuid4(),
                        agent_sub="org-12-b",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Escalation(
                        group_id=gid_allowed,
                        kind="question",
                        message_id=uuid4(),
                        message_seq=1,
                        topic="Allowed Q",
                        status="open",
                    ),
                    Escalation(
                        group_id=gid_forbidden,
                        kind="question",
                        message_id=uuid4(),
                        message_seq=2,
                        topic="Secret Non-Member Q",
                        status="open",
                    ),
                    KnowledgeItem(
                        org_id="12",
                        group_id=gid_allowed,
                        topic="Allowed KB",
                        statement="Visible",
                        status="answer",
                        source_kind="manual",
                        author_sub="human:u-pres-1",
                        stated_at=T0,
                    ),
                    KnowledgeItem(
                        org_id="12",
                        group_id=gid_forbidden,
                        topic="Secret KB",
                        statement="Hidden",
                        status="answer",
                        source_kind="manual",
                        author_sub="human:u-pres-1",
                        stated_at=T0,
                    ),
                ]
            )

    core = FakeCore()
    ctx = OrganizerContext(
        user_id="u-pres-1",
        name="President",
        eligible=True,
        is_admin=False,
        default_timezone="Asia/Shanghai",
        organizations=[
            OrganizerOrgContext(
                org_id=12,
                name="CESS",
                role="PRESIDENT",
                is_acting=False,
                powers=["activity.read_internal", "group_assistant.manage", "group_notice.send"],
                can_manage_members=True,
                can_manage_acting_presidents=True,
            )
        ],
    )
    core.add_organizer(ctx)
    core.org_groups[12] = [
        OrgGroupSummaryOut(
            group_id=gid_allowed,
            conversation_id=cid_allowed,
            name="Allowed Group",
            assistant_enabled=True,
            member_count=10,
            caller_is_member=True,
            caller_role="manager",
            can_post_notice=True,
            can_manage_assistant=True,
        ),
        OrgGroupSummaryOut(
            group_id=gid_forbidden,
            conversation_id=cid_forbidden,
            name="Non-Member Group",
            assistant_enabled=True,
            member_count=None,
            caller_is_member=False,
            caller_role=None,
            can_post_notice=False,
            can_manage_assistant=False,
        ),
    ]
    core.org_members[12] = OrgMemberListOut(
        org_id=12, can_manage_members=True, president=None, acting_presidents=[], members=[]
    )
    core.org_power_audit[12] = OrgPowerAuditOut(org_id=12, entries=[])
    core.power_catalog = PowerCatalogOut(powers=[], presets=[])

    now = [T0]
    deps = _make_deps(settings, session_factory, core, FakeMessaging(), FakeGateway(), now=now)
    tools = _ScopedPersonalTools(
        deps=deps,
        owner_user_id="u-pres-1",
        org_powers={12: frozenset(ctx.organizations[0].powers)},
        org_names={12: "CESS"},
        org_contexts={12: ctx.organizations[0]},
        now_utc=T0,
        tz_name="Asia/Shanghai",
    )

    # list_org_escalations & list_group_knowledge strictly hide non-member/unauthorized groups!
    escs = await tools.list_org_escalations(12)
    assert escs["authorized_group_ids"] == [gid_allowed]
    assert [q["topic"] for q in escs["questions"]] == ["Allowed Q"]

    kb = await tools.list_group_knowledge(12)
    assert kb["authorized_group_ids"] == [gid_allowed]
    assert [it["topic"] for it in kb["items"]] == ["Allowed KB"]

    kb_forb = await tools.list_group_knowledge(12, group_id=gid_forbidden)
    assert kb_forb["items"] == []

    # Delegation read tools work via CoreClient
    members_out = await tools.list_org_members(12)
    assert members_out.can_manage_members is True
    audit_out = await tools.get_org_power_audit(12)
    assert audit_out.org_id == 12
    cat_out = await tools.get_power_catalog()
    assert cat_out.powers == []
