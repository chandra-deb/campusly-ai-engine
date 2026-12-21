"""Tests for Core -> AI group registration API (/v1/groups/{group_id})."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import jwt
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.app import create_app
from campusly_ai.auth.core_tokens import CORE_TO_AI_AUDIENCE
from campusly_ai.db.models import Group
from campusly_ai.execution.queue import enqueue_leader_statement
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.settings import Settings
from tests.keys import KeyPair

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=UTC)


def _core_header(pair: KeyPair, scope: str = "groups:write") -> dict[str, str]:
    iat = int(T0.timestamp())
    tok = jwt.encode(
        {
            "iss": "campusly-core",
            "aud": CORE_TO_AI_AUDIENCE,
            "iat": iat,
            "exp": iat + 300,
            "scope": scope,
            "actor_id": "core-service",
        },
        pair.private_key,
        algorithm="EdDSA",
        headers={"kid": pair.kid},
    )
    return {"Authorization": f"Bearer {tok}"}


async def test_register_creates_group_with_cursor_at_floor_and_is_idempotent(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    conv_id = uuid4()
    body = {
        "org_id": "org-cess",
        "conversation_id": str(conv_id),
        "agent_sub": "org-cess-assistant",
        "agent_joined_seq": 7,
        "mode": "auto",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r1 = await client.put("/v1/groups/grp-code-sprint", json=body, headers=_core_header(pair))
        r2 = await client.put("/v1/groups/grp-code-sprint", json=body, headers=_core_header(pair))

    assert r1.status_code == 204
    assert r2.status_code == 204

    async with session_factory() as session:
        grp = (
            await session.execute(select(Group).where(Group.id == "grp-code-sprint"))
        ).scalar_one()
    assert grp.cursor_seq == 7
    assert grp.agent_joined_seq == 7
    assert grp.agent_sub == "org-cess-assistant"


async def test_register_conflict_409(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    body = {
        "org_id": "org-cess",
        "conversation_id": str(uuid4()),
        "agent_sub": "org-cess-assistant",
        "agent_joined_seq": 0,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r1 = await client.put("/v1/groups/grp-1", json=body, headers=_core_header(pair))
        r2 = await client.put(
            "/v1/groups/grp-1",
            json={**body, "org_id": "org-other"},
            headers=_core_header(pair),
        )
    assert r1.status_code == 204
    assert r2.status_code == 409
    assert r2.json() == {"error": "group_conflict"}


async def test_delete_removes_group_and_children(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    body = {
        "org_id": "org-cess",
        "conversation_id": str(uuid4()),
        "agent_sub": "org-cess-assistant",
        "agent_joined_seq": 0,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        await client.put("/v1/groups/grp-del", json=body, headers=_core_header(pair))
        async with session_factory() as session:
            async with session.begin():
                await enqueue_leader_statement(
                    session,
                    "grp-del",
                    ChatMessage(
                        id=uuid4(),
                        seq=1,
                        sender="human:leader1",
                        created_at=T0,
                        text="Room B201",
                    ),
                    now=T0,
                )
        r_del = await client.delete("/v1/groups/grp-del", headers=_core_header(pair))
        r_del_again = await client.delete("/v1/groups/grp-del", headers=_core_header(pair))
    assert r_del.status_code == 204
    assert r_del_again.status_code == 204

    async with session_factory() as session:
        assert (await session.execute(select(Group).where(Group.id == "grp-del"))).first() is None


async def test_auth_401_and_403(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    app = create_app(settings, session_factory=session_factory, clock=lambda: T0)
    body = {
        "org_id": "org-cess",
        "conversation_id": str(uuid4()),
        "agent_sub": "org-cess-assistant",
        "agent_joined_seq": 0,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        r_missing = await client.put("/v1/groups/grp-1", json=body)
        r_bad = await client.put(
            "/v1/groups/grp-1",
            json=body,
            headers={"Authorization": "Bearer not-a-jwt"},
        )
        r_wrong_scope = await client.put(
            "/v1/groups/grp-1",
            json=body,
            headers=_core_header(pair, scope="groups:read"),
        )
    assert r_missing.status_code == 401 and r_missing.json() == {"error": "unauthorized"}
    assert r_bad.status_code == 401 and r_bad.json() == {"error": "unauthorized"}
    assert r_wrong_scope.status_code == 403 and r_wrong_scope.json() == {"error": "forbidden"}
