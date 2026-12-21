"""Database schema and check constraint tests."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.db.models import Group, KnowledgeItem, Run


async def test_tables_exist(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        conn = await session.connection()
        tables = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
    assert {"groups", "processed_events", "runs", "knowledge_items", "escalations"} <= tables


async def test_group_mode_check(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    Group(
                        id="grp-bad-mode",
                        org_id="org-1",
                        conversation_id=uuid4(),
                        agent_sub="assistant-1",
                        mode="invalid",
                    )
                )


async def test_knowledge_status_check(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    KnowledgeItem(
                        org_id=sample_group.org_id,
                        group_id=sample_group.id,
                        topic="laptop",
                        statement="Bring a laptop",
                        status="maybe",
                        source_message_id=uuid4(),
                        source_seq=1,
                        author_sub="u-leader",
                        stated_at=datetime.now(UTC),
                    )
                )


async def test_lease_pair_check(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    Run(
                        group_id=sample_group.id,
                        kind="question",
                        dedupe_key=f"question:{uuid4()}",
                        sender="human:u1",
                        payload={"messages": [], "maybe": False},
                        status="running",
                        not_before=datetime.now(UTC),
                        lease_token=uuid4(),
                        leased_until=None,
                    )
                )
