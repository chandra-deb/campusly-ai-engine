"""Database schema, check constraint, and Alembic 0001 -> 0002 upgrade path tests."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from campusly_ai.db.models import Escalation, Group, KnowledgeItem, Run

REPO_ROOT = Path(__file__).resolve().parents[2]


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
                        source_kind="chat",
                        source_message_id=uuid4(),
                        source_seq=1,
                        author_sub="u-leader",
                        stated_at=datetime.now(UTC),
                    )
                )


async def test_knowledge_source_kind_and_pair_checks(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    # Invalid source_kind rejected
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    KnowledgeItem(
                        org_id=sample_group.org_id,
                        group_id=sample_group.id,
                        topic="laptop",
                        statement="Bring a laptop",
                        status="answer",
                        source_kind="bot",
                        source_message_id=None,
                        source_seq=None,
                        author_sub="u-leader",
                        stated_at=datetime.now(UTC),
                    )
                )

    # Manual item with chat message id rejected
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    KnowledgeItem(
                        org_id=sample_group.org_id,
                        group_id=sample_group.id,
                        topic="laptop",
                        statement="Bring a laptop",
                        status="answer",
                        source_kind="manual",
                        source_message_id=uuid4(),
                        source_seq=1,
                        author_sub="u-leader",
                        stated_at=datetime.now(UTC),
                    )
                )

    # Chat item with missing source_message_id rejected
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    KnowledgeItem(
                        org_id=sample_group.org_id,
                        group_id=sample_group.id,
                        topic="laptop",
                        statement="Bring a laptop",
                        status="answer",
                        source_kind="chat",
                        source_message_id=None,
                        source_seq=None,
                        author_sub="u-leader",
                        stated_at=datetime.now(UTC),
                    )
                )


async def test_escalation_closed_reason_check(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    now = datetime.now(UTC)
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Escalation(
                        group_id=sample_group.id,
                        kind="conflict",
                        message_id=uuid4(),
                        message_seq=1,
                        topic="deadline",
                        status="closed",
                        closed_reason="item_removed",
                        closed_at=now,
                    ),
                    Escalation(
                        group_id=sample_group.id,
                        kind="conflict",
                        message_id=uuid4(),
                        message_seq=2,
                        topic="venue",
                        status="closed",
                        closed_reason="retracted",
                        closed_at=now,
                    ),
                ]
            )

    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    Escalation(
                        group_id=sample_group.id,
                        kind="conflict",
                        message_id=uuid4(),
                        message_seq=3,
                        topic="bad",
                        status="closed",
                        closed_reason="unsupported_reason",
                        closed_at=now,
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


async def test_migration_0001_to_0002_upgrade_preserves_rows_and_downgrade_is_non_destructive(
    db_url: str,
) -> None:
    """Verify real PostgreSQL 0001_initial -> 0002_leader_panel upgrade with existing rows."""
    parsed = make_url(db_url)
    temp_db = f"campusly_ai_mig_{uuid4().hex[:10]}"
    admin_url = parsed.set(database="postgres")
    temp_url = parsed.set(database=temp_db)
    temp_url_str = temp_url.render_as_string(hide_password=False)

    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", temp_url_str)

    admin_engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{temp_db}"'))

        # 1. Start at released M1 revision 0001_initial and insert M1 data.
        await asyncio.to_thread(command.upgrade, cfg, "0001_initial")

        temp_engine = create_async_engine(temp_url)
        try:
            conv_id = uuid4()
            msg_id = uuid4()
            now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
            async with temp_engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO groups (id, org_id, conversation_id, agent_sub) "
                        "VALUES ('grp-mig', 'org-cess', :conv, 'org-cess-assistant')"
                    ),
                    {"conv": conv_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO knowledge_items "
                        "(org_id, group_id, activity_id, topic, statement, status, "
                        "source_message_id, source_seq, author_sub, stated_at) "
                        "VALUES ('org-cess', 'grp-mig', 101, 'laptop', 'Bring laptop', 'answer', "
                        ":msg_id, 5, 'u-chandra', :now)"
                    ),
                    {"msg_id": msg_id, "now": now},
                )

            # 2. Upgrade 0001_initial -> 0002_leader_panel (head).
            await asyncio.to_thread(command.upgrade, cfg, "head")

            async with temp_engine.begin() as conn:
                row = (
                    await conn.execute(
                        text(
                            "SELECT source_kind, source_message_id, source_seq, removed_by "
                            "FROM knowledge_items WHERE group_id = 'grp-mig'"
                        )
                    )
                ).one()
                assert row[0] == "chat"
                assert row[1] == msg_id
                assert row[2] == 5
                assert row[3] is None

                # Insert a manual knowledge item enabled by 0002.
                await conn.execute(
                    text(
                        "INSERT INTO knowledge_items "
                        "(org_id, group_id, activity_id, topic, statement, status, "
                        "source_kind, source_message_id, source_seq, author_sub, stated_at) "
                        "VALUES ('org-cess', 'grp-mig', 101, 'snacks', 'Free pizza', 'answer', "
                        "'manual', NULL, NULL, 'u-chandra', :now)"
                    ),
                    {"now": now},
                )

            # 3. Non-destructive downgrade refuses while manual rows exist (no silent deletion).
            with pytest.raises((IntegrityError, DBAPIError)):
                await asyncio.to_thread(command.downgrade, cfg, "0001_initial")

            # Removing manual rows allows clean downgrade & re-upgrade on disposable DBs.
            async with temp_engine.begin() as conn:
                await conn.execute(text("DELETE FROM knowledge_items WHERE source_kind = 'manual'"))
            await asyncio.to_thread(command.downgrade, cfg, "0001_initial")
            await asyncio.to_thread(command.upgrade, cfg, "head")
        finally:
            await temp_engine.dispose()
    finally:
        async with admin_engine.connect() as conn:
            await conn.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :db AND pid <> pg_backend_pid()"
                ),
                {"db": temp_db},
            )
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db}"'))
        await admin_engine.dispose()
