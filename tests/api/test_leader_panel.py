"""Real-PostgreSQL API, isolation, and concurrency tests for M2 Leader Panel endpoints."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import jwt
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.knowledge.store import (
    active_items,
    add_item,
    close_escalation,
    open_escalation,
)
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.settings import Settings
from tests.keys import KeyPair

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def _core_header(
    pair: KeyPair,
    scope: str,
    *,
    actor_id: str | None = "u-chandra",
) -> dict[str, str]:
    iat = int(T0.timestamp())
    payload: dict[str, Any] = {
        "iss": "campusly-core",
        "aud": CORE_TO_AI_AUDIENCE,
        "iat": iat,
        "exp": iat + 300,
        "scope": scope,
    }
    if actor_id is not None:
        payload["actor_id"] = actor_id
    tok = jwt.encode(
        payload,
        pair.private_key,
        algorithm="EdDSA",
        headers={"kid": pair.kid},
    )
    return {"Authorization": f"Bearer {tok}"}


def _msg(seq: int, sender: str = "human:u-chandra", text: str = "fact") -> ChatMessage:
    return ChatMessage(
        id=uuid4(),
        seq=seq,
        sender=sender,
        created_at=T0 - timedelta(minutes=10) + timedelta(seconds=seq),
        text=text,
    )


async def test_m2_scope_matrix_401_403_404_and_extra_forbid(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)

    routes: list[tuple[str, str, str, dict[str, Any] | None]] = [
        ("GET", f"/v1/groups/{sample_group.id}/settings", "groups:read", None),
        ("PATCH", f"/v1/groups/{sample_group.id}/settings", "groups:write", {"mode": "off"}),
        ("GET", f"/v1/groups/{sample_group.id}/knowledge", "knowledge:read", None),
        (
            "POST",
            f"/v1/groups/{sample_group.id}/knowledge",
            "knowledge:write",
            {"topic": "wifi", "statement": "Campus Wi-Fi works"},
        ),
        (
            "PATCH",
            f"/v1/groups/{sample_group.id}/knowledge/999",
            "knowledge:write",
            {"statement": "Updated"},
        ),
        ("DELETE", f"/v1/groups/{sample_group.id}/knowledge/999", "knowledge:write", None),
        ("GET", f"/v1/groups/{sample_group.id}/escalations", "escalations:read", None),
        (
            "POST",
            f"/v1/groups/{sample_group.id}/escalations/999/dismiss",
            "escalations:write",
            None,
        ),
        (
            "POST",
            f"/v1/groups/{sample_group.id}/conflicts/999/resolve",
            "escalations:write",
            {"action": "confirm_core"},
        ),
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        for method, path, required_scope, body in routes:
            # Missing auth -> 401
            r_unauth = await client.request(method, path, json=body)
            assert r_unauth.status_code == 401, (method, path)
            assert r_unauth.json() == {"error": "unauthorized"}

            # Wrong scope -> 403
            wrong_scope = "unrelated:scope" if required_scope != "unrelated:scope" else "other"
            r_forb = await client.request(
                method, path, json=body, headers=_core_header(pair, wrong_scope)
            )
            assert r_forb.status_code == 403, (method, path)
            assert r_forb.json() == {"error": "forbidden"}

            # Nonexistent group -> 404 group_not_found
            missing_path = path.replace(sample_group.id, "grp-missing")
            r_missing = await client.request(
                method, missing_path, json=body, headers=_core_header(pair, required_scope)
            )
            assert r_missing.status_code == 404, (method, missing_path)
            assert r_missing.json() == {"error": "group_not_found"}

        # Strict extra="forbid" checks
        r_extra_settings = await client.patch(
            f"/v1/groups/{sample_group.id}/settings",
            json={"mode": "off", "extra": 1},
            headers=_core_header(pair, "groups:write"),
        )
        assert r_extra_settings.status_code == 422

        r_extra_create = await client.post(
            f"/v1/groups/{sample_group.id}/knowledge",
            json={"topic": "t", "statement": "s", "org_id": "hijack"},
            headers=_core_header(pair, "knowledge:write"),
        )
        assert r_extra_create.status_code == 422

        r_extra_resolve = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/1/resolve",
            json={"action": "confirm_core", "winning_item_id": 1},
            headers=_core_header(pair, "escalations:write"),
        )
        assert r_extra_resolve.status_code == 422


async def test_group_settings_get_and_patch(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    read_h = _core_header(pair, "groups:read")
    write_h = _core_header(pair, "groups:write")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r0 = await client.get(f"/v1/groups/{sample_group.id}/settings", headers=read_h)
        assert r0.status_code == 200
        assert r0.json() == {
            "group_id": sample_group.id,
            "mode": "auto",
            "paused_until": None,
            "is_paused": False,
        }

        # Pause 1 hour into future without changing mode
        future = (T0 + timedelta(hours=1)).isoformat()
        r1 = await client.patch(
            f"/v1/groups/{sample_group.id}/settings",
            json={"paused_until": future},
            headers=write_h,
        )
        assert r1.status_code == 200
        assert r1.json()["mode"] == "auto"
        assert r1.json()["is_paused"] is True

        # Switch mode without clearing paused_until
        r2 = await client.patch(
            f"/v1/groups/{sample_group.id}/settings",
            json={"mode": "mention_only"},
            headers=write_h,
        )
        assert r2.status_code == 200
        assert r2.json()["mode"] == "mention_only"
        assert r2.json()["is_paused"] is True

        # Clear pause explicitly with null
        r3 = await client.patch(
            f"/v1/groups/{sample_group.id}/settings",
            json={"paused_until": None},
            headers=write_h,
        )
        assert r3.status_code == 200
        assert r3.json()["paused_until"] is None
        assert r3.json()["is_paused"] is False

        # Reject empty body, null mode, and naive timestamp
        assert (
            await client.patch(f"/v1/groups/{sample_group.id}/settings", json={}, headers=write_h)
        ).status_code == 422
        assert (
            await client.patch(
                f"/v1/groups/{sample_group.id}/settings", json={"mode": None}, headers=write_h
            )
        ).status_code == 422
        assert (
            await client.patch(
                f"/v1/groups/{sample_group.id}/settings",
                json={"paused_until": "2026-12-22T15:00:00"},
                headers=write_h,
            )
        ).status_code == 422


async def test_knowledge_crud_filters_pagination_isolation_and_undo(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    pair, _ = core_keypair
    sibling = Group(
        id="grp-sibling",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    msg1 = _msg(1, text="Bring charger")
    msg2 = _msg(2, text="Certificates pending")
    async with session_factory() as session:
        async with session.begin():
            session.add(sibling)
            k_chat1 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="charger",
                statement="Bring a charger",
                status="answer",
                source=msg1,
                stated_at=msg1.created_at,
            )
            k_chat2 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="certificates",
                statement="Waiting on teacher",
                status="pending",
                source=msg2,
                stated_at=msg2.created_at,
            )
            k_sibling = await add_item(
                session,
                sibling.id,
                org_id="org-cess",
                activity_id=101,
                topic="charger",
                statement="Chargers provided",
                status="answer",
                source=_msg(3),
                stated_at=T0,
            )
            # Sibling conflict touching k_chat1 and k_sibling
            sibling_conf, _ = await open_escalation(
                session,
                sibling.id,
                kind="conflict",
                message=_msg(4),
                topic="charger",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_chat1.id, k_sibling.id],
            )
            k1_id, k2_id, k_sib_id, sib_conf_id = (
                k_chat1.id,
                k_chat2.id,
                k_sibling.id,
                sibling_conf.id,
            )

    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    read_h = _core_header(pair, "knowledge:read")
    write_h = _core_header(pair, "knowledge:write", actor_id="u-chandra")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        # 1. GET filters: local-only, source_message_id (inline Undo lookup), pagination
        r_msg = await client.get(
            f"/v1/groups/{sample_group.id}/knowledge",
            params={"source_message_id": str(msg1.id)},
            headers=read_h,
        )
        assert r_msg.status_code == 200
        assert [i["id"] for i in r_msg.json()["items"]] == [k1_id]
        assert r_msg.json()["items"][0]["source_kind"] == "chat"

        # 2. POST manual knowledge (author_sub defaults from JWT actor_id)
        r_create = await client.post(
            f"/v1/groups/{sample_group.id}/knowledge",
            json={
                "topic": "  parking  ",
                "statement": "  Free parking at Lot C  ",
                "activity_id": 101,
            },
            headers=write_h,
        )
        assert r_create.status_code == 201
        created = r_create.json()
        assert created["topic"] == "parking"
        assert created["statement"] == "Free parking at Lot C"
        assert created["source_kind"] == "manual"
        assert created["source_message_id"] is None
        assert created["source_seq"] is None
        assert created["author_sub"] == "u-chandra"

        # Missing both author_sub and JWT actor_id -> 422 author_required
        r_no_author = await client.post(
            f"/v1/groups/{sample_group.id}/knowledge",
            json={"topic": "x", "statement": "y"},
            headers=_core_header(pair, "knowledge:write", actor_id=None),
        )
        assert r_no_author.status_code == 422
        assert r_no_author.json() == {"error": "author_required"}

        # Keyset pagination (3 active local items -> limit=2 returns 2 + next_cursor, then 1 + None)
        p1 = await client.get(
            f"/v1/groups/{sample_group.id}/knowledge", params={"limit": 2}, headers=read_h
        )
        assert len(p1.json()["items"]) == 2
        assert p1.json()["next_cursor"] == k2_id
        p2 = await client.get(
            f"/v1/groups/{sample_group.id}/knowledge",
            params={"limit": 2, "cursor": p1.json()["next_cursor"]},
            headers=read_h,
        )
        assert [i["id"] for i in p2.json()["items"]] == [created["id"]]
        assert p2.json()["next_cursor"] is None

        # Cross-group isolation: cannot PATCH or DELETE sibling's item (404, no leak)
        r_foreign_patch = await client.patch(
            f"/v1/groups/{sample_group.id}/knowledge/{k_sib_id}",
            json={"statement": "Hijack"},
            headers=write_h,
        )
        assert r_foreign_patch.status_code == 404
        assert r_foreign_patch.json() == {"error": "knowledge_not_found"}

        r_foreign_del = await client.delete(
            f"/v1/groups/{sample_group.id}/knowledge/{k_sib_id}",
            headers=write_h,
        )
        assert r_foreign_del.status_code == 404

        # 3. PATCH supersedes k1 -> manual replacement AND closes sibling conflict!
        r_patch = await client.patch(
            f"/v1/groups/{sample_group.id}/knowledge/{k1_id}",
            json={"statement": "Power strips and chargers are provided", "activity_id": None},
            headers=write_h,
        )
        assert r_patch.status_code == 200
        patched = r_patch.json()
        assert patched["superseded_item_id"] == k1_id
        assert patched["closed_conflict_ids"] == [sib_conf_id]
        assert patched["item"]["source_kind"] == "manual"
        assert patched["item"]["activity_id"] is None
        assert patched["item"]["topic"] == "charger"

        # Stale PATCH or DELETE against already-superseded k1 -> 409 knowledge_inactive
        r_stale_patch = await client.patch(
            f"/v1/groups/{sample_group.id}/knowledge/{k1_id}",
            json={"statement": "Too late"},
            headers=write_h,
        )
        assert r_stale_patch.status_code == 409
        assert r_stale_patch.json() == {"error": "knowledge_inactive"}

        r_stale_undo = await client.delete(
            f"/v1/groups/{sample_group.id}/knowledge/{k1_id}",
            headers=write_h,
        )
        assert r_stale_undo.status_code == 409
        assert r_stale_undo.json() == {"error": "knowledge_inactive"}

        # 4. DELETE active item (inline Undo) -> 204, idempotent 204 on replay
        r_del1 = await client.delete(
            f"/v1/groups/{sample_group.id}/knowledge/{k2_id}",
            headers=write_h,
        )
        r_del2 = await client.delete(
            f"/v1/groups/{sample_group.id}/knowledge/{k2_id}",
            headers=write_h,
        )
        assert r_del1.status_code == 204
        assert r_del2.status_code == 204

    async with session_factory() as session:
        removed_row = (
            await session.execute(select(KnowledgeItem).where(KnowledgeItem.id == k2_id))
        ).scalar_one()
        assert removed_row.removed_at == T0
        assert removed_row.removed_by == "u-chandra"
        sib_conf_row = (
            await session.execute(select(Escalation).where(Escalation.id == sib_conf_id))
        ).scalar_one()
        assert sib_conf_row.status == "closed"
        assert sib_conf_row.closed_reason == "resolved"
        assert sib_conf_row.closed_by == "u-chandra"


async def test_escalations_list_redacts_sibling_message_ids_and_dismiss(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    pair, _ = core_keypair
    sibling = Group(
        id="grp-sibling",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    other_org = Group(
        id="grp-other-org",
        org_id="org-debate",
        conversation_id=uuid4(),
        agent_sub="org-debate-assistant",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add_all([sibling, other_org])
            k_local = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Java is fine",
                status="answer",
                source=_msg(1),
                stated_at=T0,
            )
            k_sib = await add_item(
                session,
                sibling.id,
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Python only",
                status="answer",
                source=_msg(2),
                stated_at=T0,
            )
            k_foreign_org = await add_item(
                session,
                other_org.id,
                org_id="org-debate",
                activity_id=201,
                topic="secret",
                statement="Other org secret",
                status="answer",
                source=_msg(3),
                stated_at=T0,
            )
            q_open, _ = await open_escalation(
                session,
                sample_group.id,
                kind="question",
                message=_msg(10, sender="human:u-s1", text="Can we bring guests?"),
                topic="guests",
                activity_id=101,
                asker_sub="u-s1",
            )
            q_answered, _ = await open_escalation(
                session,
                sample_group.id,
                kind="question",
                message=_msg(11, sender="human:u-s2", text="Answered already"),
                topic="done",
                activity_id=101,
                asker_sub="u-s2",
            )
            await close_escalation(
                session, sample_group.id, q_answered.id, reason="leader_replied", now=T0
            )
            conf_ll, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(12),
                topic="language",
                activity_id=101,
                asker_sub=None,
                # Deliberately include a foreign-org id to prove cross-org hydration is blocked
                knowledge_item_ids=[k_local.id, k_sib.id, k_foreign_org.id],
                conflict_details={"summary": "Java vs Python"},
            )
            conf_core, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(13),
                topic="deadline",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[],
                conflict_details={"core_field": "registration_close", "core_value": "Friday"},
            )
            q_open_id, q_ans_id, conf_ll_id, conf_core_id = (
                q_open.id,
                q_answered.id,
                conf_ll.id,
                conf_core.id,
            )
            k_local_id, k_sib_id = k_local.id, k_sib.id

    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    read_h = _core_header(pair, "escalations:read")
    write_h = _core_header(pair, "escalations:write", actor_id="u-chandra")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r_list = await client.get(f"/v1/groups/{sample_group.id}/escalations", headers=read_h)
        assert r_list.status_code == 200
        data = r_list.json()
        assert [q["id"] for q in data["questions"]] == [q_open_id]
        assert [c["id"] for c in data["conflicts"]] == [conf_ll_id, conf_core_id]

        c_ll = data["conflicts"][0]
        assert c_ll["conflict_type"] == "leader_vs_leader"
        assert [i["id"] for i in c_ll["items"]] == [k_local_id, k_sib_id]
        # Local item includes source_message_id; sibling item redacts source_message_id & seq!
        assert c_ll["items"][0]["is_local"] is True
        assert c_ll["items"][0]["source_message_id"] is not None
        assert c_ll["items"][1]["is_local"] is False
        assert c_ll["items"][1]["source_message_id"] is None
        assert c_ll["items"][1]["source_seq"] is None
        assert data["conflicts"][1]["conflict_type"] == "leader_vs_core"

        # Dismiss open question -> 200, idempotent on replay
        r_dis1 = await client.post(
            f"/v1/groups/{sample_group.id}/escalations/{q_open_id}/dismiss", headers=write_h
        )
        r_dis2 = await client.post(
            f"/v1/groups/{sample_group.id}/escalations/{q_open_id}/dismiss", headers=write_h
        )
        assert r_dis1.status_code == 200
        assert r_dis1.json()["closed_reason"] == "dismissed"
        assert r_dis1.json()["closed_by"] == "u-chandra"
        assert r_dis2.status_code == 200

        # Dismissing escalation already closed for another reason -> 409
        r_closed = await client.post(
            f"/v1/groups/{sample_group.id}/escalations/{q_ans_id}/dismiss", headers=write_h
        )
        assert r_closed.status_code == 409
        assert r_closed.json() == {"error": "escalation_already_closed"}

        # Foreign group cannot dismiss sample_group's escalation -> 404
        r_foreign = await client.post(
            f"/v1/groups/{sibling.id}/escalations/{conf_core_id}/dismiss", headers=write_h
        )
        assert r_foreign.status_code == 404
        assert r_foreign.json() == {"error": "escalation_not_found"}


async def test_resolve_conflict_same_group_cross_group_and_core(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    pair, _ = core_keypair
    sibling = Group(
        id="grp-sibling",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add(sibling)
            # 1. Same-group conflict items
            k1 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Room B201",
                status="answer",
                source=_msg(1),
                stated_at=T0,
            )
            k2 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Main Auditorium A101",
                status="answer",
                source=_msg(2),
                stated_at=T0,
            )
            conf_local, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(3),
                topic="venue",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k1.id, k2.id],
            )

            # 2. Cross-group conflict where Group A picks LOCAL winner
            k_a_local = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Java is allowed",
                status="answer",
                source=_msg(4),
                stated_at=T0,
            )
            k_b_sib = await add_item(
                session,
                sibling.id,
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Python only",
                status="answer",
                source=_msg(5),
                stated_at=T0,
            )
            conf_cross_a, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(6),
                topic="language",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_a_local.id, k_b_sib.id],
            )
            conf_cross_b, _ = await open_escalation(
                session,
                sibling.id,
                kind="conflict",
                message=_msg(7),
                topic="language",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_a_local.id, k_b_sib.id],
            )

            # 3. Cross-group conflict where Group A picks SIBLING winner
            k_a_loser = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="teams",
                statement="Solo only",
                status="answer",
                source=_msg(8),
                stated_at=T0,
            )
            k_b_winner = await add_item(
                session,
                sibling.id,
                org_id="org-cess",
                activity_id=101,
                topic="teams",
                statement="Teams of 2-4 allowed",
                status="answer",
                source=_msg(9),
                stated_at=T0,
            )
            conf_pick_sib, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(10),
                topic="teams",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_a_loser.id, k_b_winner.id],
            )

            # 4. Leader-vs-Core conflict
            conf_core, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(11),
                topic="deadline",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[],
                conflict_details={"core_field": "registration_close", "core_value": "Friday 23:59"},
            )

            ids = {
                "k1": k1.id,
                "k2": k2.id,
                "conf_local": conf_local.id,
                "k_a_local": k_a_local.id,
                "k_b_sib": k_b_sib.id,
                "conf_cross_a": conf_cross_a.id,
                "conf_cross_b": conf_cross_b.id,
                "k_a_loser": k_a_loser.id,
                "k_b_winner": k_b_winner.id,
                "conf_pick_sib": conf_pick_sib.id,
                "conf_core": conf_core.id,
            }

    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    esc_h = _core_header(pair, "escalations:write", actor_id="u-chandra")
    grp_h = _core_header(pair, "groups:write", actor_id="u-chandra")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        # 1. Same-group choose_item -> k2 wins, k1 superseded_by=k2, template suggestion returned
        r_local = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_local']}/resolve",
            json={"action": "choose_item", "winning_item_id": ids["k2"]},
            headers=esc_h,
        )
        assert r_local.status_code == 200
        body_local = r_local.json()
        assert body_local["closed_reason"] == "resolved"
        assert body_local["closed_by"] == "u-chandra"
        assert body_local["resolution"] == {
            "action": "choose_item",
            "winning_item_id": ids["k2"],
            "superseded_item_ids": [ids["k1"]],
            "removed_item_ids": [],
            "unchanged_foreign_item_ids": [],
        }
        assert (
            body_local["clarification_suggestion"] == "Quick update on venue: Main Auditorium A101"
        )

        # Re-resolving closed conflict -> 409 conflict_already_closed
        r_again = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_local']}/resolve",
            json={"action": "choose_item", "winning_item_id": ids["k2"]},
            headers=esc_h,
        )
        assert r_again.status_code == 409
        assert r_again.json() == {"error": "conflict_already_closed"}

        # 2. Cross-group picking LOCAL winner -> closes ONLY local conflict; sibling untouched!
        r_cross = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_cross_a']}/resolve",
            json={"action": "choose_item", "winning_item_id": ids["k_a_local"]},
            headers=esc_h,
        )
        assert r_cross.status_code == 200
        assert r_cross.json()["resolution"] == {
            "action": "choose_item",
            "winning_item_id": ids["k_a_local"],
            "superseded_item_ids": [],
            "removed_item_ids": [],
            "unchanged_foreign_item_ids": [ids["k_b_sib"]],
        }
        assert r_cross.json()["closed_related_conflict_ids"] == []

        # Verify sibling's knowledge item and sibling's own conflict remain untouched and open!
        async with session_factory() as session:
            sib_k = (
                await session.execute(
                    select(KnowledgeItem).where(KnowledgeItem.id == ids["k_b_sib"])
                )
            ).scalar_one()
            sib_c = (
                await session.execute(
                    select(Escalation).where(Escalation.id == ids["conf_cross_b"])
                )
            ).scalar_one()
            assert sib_k.removed_at is None and sib_k.superseded_by is None
            assert sib_c.status == "open"

        # 3. Cross-group picking SIBLING winner -> soft-removes local loser (no cross-group FK!)
        r_pick_sib = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_pick_sib']}/resolve",
            json={"action": "choose_item", "winning_item_id": ids["k_b_winner"]},
            headers=esc_h,
        )
        assert r_pick_sib.status_code == 200
        assert r_pick_sib.json()["resolution"] == {
            "action": "choose_item",
            "winning_item_id": ids["k_b_winner"],
            "superseded_item_ids": [],
            "removed_item_ids": [ids["k_a_loser"]],
            "unchanged_foreign_item_ids": [],
        }
        assert (
            r_pick_sib.json()["clarification_suggestion"]
            == "Quick update on teams: Teams of 2-4 allowed"
        )

        # Delete sibling group -> verify local loser k_a_loser is NOT resurrected!
        assert (await client.delete(f"/v1/groups/{sibling.id}", headers=grp_h)).status_code == 204
        async with session_factory() as session:
            loser_row = (
                await session.execute(
                    select(KnowledgeItem).where(KnowledgeItem.id == ids["k_a_loser"])
                )
            ).scalar_one()
            assert loser_row.removed_at == T0
            assert loser_row.superseded_by is None
            assert ids["k_a_loser"] not in [
                i.id for i in await active_items(session, sample_group.id)
            ]

        # 4. Leader-vs-Core conflict: choose_item rejected, confirm_core succeeds with template
        r_bad_core = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_core']}/resolve",
            json={"action": "choose_item", "winning_item_id": ids["k2"]},
            headers=esc_h,
        )
        assert r_bad_core.status_code == 409
        assert r_bad_core.json() == {"error": "core_conflict_requires_confirm_core"}

        r_core = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_core']}/resolve",
            json={"action": "confirm_core"},
            headers=esc_h,
        )
        assert r_core.status_code == 200
        assert r_core.json()["resolution"] == {
            "action": "confirm_core",
            "removed_item_ids": [],
            "unchanged_foreign_item_ids": [],
        }
        assert (
            r_core.json()["clarification_suggestion"]
            == "Quick update on deadline: the activity page is correct "
            "(registration close: Friday 23:59)."
        )


async def test_concurrent_conflict_resolution_and_undo_no_deadlock(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    """Real PostgreSQL concurrency: racing resolutions, Undo vs resolve, and delete vs create."""
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    esc_h = _core_header(pair, "escalations:write", actor_id="u-leader-a")
    esc_h2 = _core_header(pair, "escalations:write", actor_id="u-leader-b")
    know_h = _core_header(pair, "knowledge:write", actor_id="u-leader-b")
    grp_h = _core_header(pair, "groups:write", actor_id="u-admin")

    # Scenario A: Two leaders race to resolve the same conflict with opposing winners.
    async with session_factory() as session:
        async with session.begin():
            k1 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="room",
                statement="Room B201",
                status="answer",
                source=_msg(1),
                stated_at=T0,
            )
            k2 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="room",
                statement="Room B202",
                status="answer",
                source=_msg(2),
                stated_at=T0,
            )
            conf1, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(3),
                topic="room",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k1.id, k2.id],
            )
            k1_id, k2_id, c1_id = k1.id, k2.id, conf1.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r_a, r_b = await asyncio.gather(
            client.post(
                f"/v1/groups/{sample_group.id}/conflicts/{c1_id}/resolve",
                json={"action": "choose_item", "winning_item_id": k1_id},
                headers=esc_h,
            ),
            client.post(
                f"/v1/groups/{sample_group.id}/conflicts/{c1_id}/resolve",
                json={"action": "choose_item", "winning_item_id": k2_id},
                headers=esc_h2,
            ),
        )
        statuses = sorted([r_a.status_code, r_b.status_code])
        assert statuses == [200, 409]
        winner_resp = r_a if r_a.status_code == 200 else r_b
        loser_resp = r_b if r_a.status_code == 200 else r_a
        assert loser_resp.json() == {"error": "conflict_already_closed"}
        winning_id = winner_resp.json()["resolution"]["winning_item_id"]

        async with session_factory() as session:
            active = await active_items(session, sample_group.id)
            assert [i.id for i in active] == [winning_id]

    # Scenario B: Undo (DELETE knowledge) racing against Resolve choosing that same item.
    async with session_factory() as session:
        async with session.begin():
            k3 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="snack",
                statement="Pizza",
                status="answer",
                source=_msg(4),
                stated_at=T0,
            )
            k4 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="snack",
                statement="Sandwiches",
                status="answer",
                source=_msg(5),
                stated_at=T0,
            )
            conf2, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(6),
                topic="snack",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k3.id, k4.id],
            )
            k3_id, c2_id = k3.id, conf2.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r_undo, r_res = await asyncio.gather(
            client.delete(
                f"/v1/groups/{sample_group.id}/knowledge/{k3_id}",
                headers=know_h,
            ),
            client.post(
                f"/v1/groups/{sample_group.id}/conflicts/{c2_id}/resolve",
                json={"action": "choose_item", "winning_item_id": k3_id},
                headers=esc_h,
            ),
        )
        assert r_undo.status_code == 204
        assert r_res.status_code in (200, 409)
        if r_res.status_code == 409:
            assert r_res.json()["error"] in ("conflict_already_closed", "winning_item_inactive")

        async with session_factory() as session:
            c2_row = (
                await session.execute(select(Escalation).where(Escalation.id == c2_id))
            ).scalar_one()
            assert c2_row.status == "closed"
            assert c2_row.closed_reason in ("item_removed", "resolved")

    # Scenario C: Group delete racing against manual knowledge creation (no 500 FK violation).
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r_del_grp, r_post_k = await asyncio.gather(
            client.delete(f"/v1/groups/{sample_group.id}", headers=grp_h),
            client.post(
                f"/v1/groups/{sample_group.id}/knowledge",
                json={"topic": "race", "statement": "Should not 500"},
                headers=know_h,
            ),
        )
        assert r_del_grp.status_code == 204
        assert r_post_k.status_code in (201, 404)
        if r_post_k.status_code == 404:
            assert r_post_k.json() == {"error": "group_not_found"}


async def test_resolve_conflict_edge_errors_and_confirm_core_removes_only_local_items(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    pair, _ = core_keypair
    sibling = Group(
        id="grp-sibling",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add(sibling)
            k_a = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="fee",
                statement="Free entry",
                status="answer",
                source=_msg(1),
                stated_at=T0,
            )
            k_b = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="fee",
                statement="$5 entry",
                status="answer",
                source=_msg(2),
                stated_at=T0,
            )
            k_other = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="other",
                statement="Unrelated item",
                status="answer",
                source=_msg(3),
                stated_at=T0,
            )
            k_sib = await add_item(
                session,
                sibling.id,
                org_id="org-cess",
                activity_id=101,
                topic="deadline",
                statement="Sibling deadline claim",
                status="answer",
                source=_msg(4),
                stated_at=T0,
            )
            q_esc, _ = await open_escalation(
                session,
                sample_group.id,
                kind="question",
                message=_msg(5, sender="human:u1"),
                topic="q",
                activity_id=101,
                asker_sub="u1",
            )
            conf_ll, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(6),
                topic="fee",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_a.id, k_b.id],
            )
            conf_core, _ = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=_msg(7),
                topic="deadline",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_other.id, k_sib.id],
                conflict_details={"core_value": "24 Dec 23:59"},
            )
            # Mark k_a inactive manually while leaving conf_ll open to test winning_item_inactive
            k_a.removed_at = T0
            ids = {
                "k_a": k_a.id,
                "k_other": k_other.id,
                "k_sib": k_sib.id,
                "q_esc": q_esc.id,
                "conf_ll": conf_ll.id,
                "conf_core": conf_core.id,
            }

    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    esc_w = _core_header(pair, "escalations:write", actor_id="u-chandra")
    esc_r = _core_header(pair, "escalations:read", actor_id="u-chandra")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        # Question ID is not a conflict -> 404 conflict_not_found
        r_q = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['q_esc']}/resolve",
            json={"action": "confirm_core"},
            headers=esc_w,
        )
        assert r_q.status_code == 404
        assert r_q.json() == {"error": "conflict_not_found"}

        # confirm_core on leader-vs-leader conflict -> 409 not_a_core_conflict
        r_not_core = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_ll']}/resolve",
            json={"action": "confirm_core"},
            headers=esc_w,
        )
        assert r_not_core.status_code == 409
        assert r_not_core.json() == {"error": "not_a_core_conflict"}

        # choose_item with item not part of conflict -> 409 invalid_winning_item
        r_wrong_item = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_ll']}/resolve",
            json={"action": "choose_item", "winning_item_id": ids["k_other"]},
            headers=esc_w,
        )
        assert r_wrong_item.status_code == 409
        assert r_wrong_item.json() == {"error": "invalid_winning_item"}

        # choose_item with inactive item -> 409 winning_item_inactive
        r_inactive = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_ll']}/resolve",
            json={"action": "choose_item", "winning_item_id": ids["k_a"]},
            headers=esc_w,
        )
        assert r_inactive.status_code == 409
        assert r_inactive.json() == {"error": "winning_item_inactive"}

        # confirm_core removes local k_other, leaves sibling k_sib untouched, formats value-only
        r_core = await client.post(
            f"/v1/groups/{sample_group.id}/conflicts/{ids['conf_core']}/resolve",
            json={"action": "confirm_core"},
            headers=esc_w,
        )
        assert r_core.status_code == 200
        assert r_core.json()["resolution"] == {
            "action": "confirm_core",
            "removed_item_ids": [ids["k_other"]],
            "unchanged_foreign_item_ids": [ids["k_sib"]],
        }
        assert (
            r_core.json()["clarification_suggestion"]
            == "Quick update on deadline: the activity page is correct (24 Dec 23:59)."
        )

        # GET /escalations?status=closed surfaces the resolved conflict with resolution metadata
        r_closed = await client.get(
            f"/v1/groups/{sample_group.id}/escalations",
            params={"status": "closed"},
            headers=esc_r,
        )
        assert r_closed.status_code == 200
        assert [c["id"] for c in r_closed.json()["conflicts"]] == [ids["conf_core"]]
        assert r_closed.json()["conflicts"][0]["closed_by"] == "u-chandra"

    async with session_factory() as session:
        sib_row = (
            await session.execute(select(KnowledgeItem).where(KnowledgeItem.id == ids["k_sib"]))
        ).scalar_one()
        assert sib_row.removed_at is None


async def test_concurrent_edit_and_undo_on_same_item_no_deadlock(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
    sample_group: Group,
) -> None:
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    know_h1 = _core_header(pair, "knowledge:write", actor_id="u-leader-a")
    know_h2 = _core_header(pair, "knowledge:write", actor_id="u-leader-b")

    async with session_factory() as session:
        async with session.begin():
            item = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="wifi",
                statement="Password is abc",
                status="answer",
                source=_msg(1),
                stated_at=T0,
            )
            item_id = item.id

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r_patch, r_del = await asyncio.gather(
            client.patch(
                f"/v1/groups/{sample_group.id}/knowledge/{item_id}",
                json={"statement": "Password is xyz"},
                headers=know_h1,
            ),
            client.delete(
                f"/v1/groups/{sample_group.id}/knowledge/{item_id}",
                headers=know_h2,
            ),
        )
        # Either PATCH won first (200, DELETE sees superseded -> 409) or DELETE won first
        # (204, PATCH sees removed -> 409).
        assert sorted([r_patch.status_code, r_del.status_code]) in ([200, 409], [204, 409])
        if r_patch.status_code == 200:
            assert r_del.status_code == 409 and r_del.json() == {"error": "knowledge_inactive"}
        else:
            assert r_del.status_code == 204
            assert r_patch.status_code == 409 and r_patch.json() == {"error": "knowledge_inactive"}
