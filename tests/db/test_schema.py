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

from campusly_ai.db.models import (
    Escalation,
    Group,
    KnowledgeItem,
    PersonalDm,
    Proposal,
    Run,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


async def test_tables_exist(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        conn = await session.connection()
        tables = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
    assert {
        "groups",
        "processed_events",
        "runs",
        "knowledge_items",
        "escalations",
        "personal_dms",
        "proposals",
        "proposal_revisions",
    } <= tables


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


async def test_v2_personal_dm_and_proposal_constraints(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify V2 check constraints and partial unique active-proposal index on PostgreSQL."""
    now = datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC)
    conv_id = uuid4()

    # 1. agent_sub MUST equal 'pa-' || user_id
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    PersonalDm(
                        user_id="u-pres-1",
                        conversation_id=conv_id,
                        agent_sub="pa-wrong-user",
                    )
                )

    # 2. Valid PersonalDm + single active proposal per owner enforced by uq_proposals_active_owner
    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(
                    user_id="u-pres-1",
                    conversation_id=conv_id,
                    agent_sub="pa-u-pres-1",
                )
            )
            session.add(
                Proposal(
                    id=uuid4(),
                    owner_user_id="u-pres-1",
                    conversation_id=conv_id,
                    org_id=12,
                    org_name="CESS",
                    kind="create_activity_bundle",
                    title="Workshop 1",
                    summary="Summary 1",
                    preferred_variant="publish",
                    status="pending_approval",
                    expires_at=now,
                )
            )

    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    Proposal(
                        id=uuid4(),
                        owner_user_id="u-pres-1",
                        conversation_id=conv_id,
                        org_id=12,
                        org_name="CESS",
                        kind="create_activity_bundle",
                        title="Workshop 2",
                        summary="Summary 2",
                        preferred_variant="draft",
                        status="pending_approval",
                        expires_at=now,
                    )
                )

    # 3. ck_runs_target_scope rejects personal_dm_turn with group_id set or missing user_id
    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            async with session.begin():
                session.add(
                    Run(
                        group_id=None,
                        personal_dm_user_id=None,
                        kind="personal_dm_turn",
                        dedupe_key=f"bad:{uuid4()}",
                        sender="human:u-pres-1",
                        payload={"messages": []},
                        status="pending",
                        not_before=now,
                    )
                )


async def test_migration_0003_to_0004_upgrade_and_non_destructive_downgrade(
    db_url: str,
) -> None:
    """Verify real PostgreSQL 0003 -> 0004 upgrade preserves data and refuses destructive down."""
    parsed = make_url(db_url)
    temp_db = f"campusly_ai_mig4_{uuid4().hex[:10]}"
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

        # Start at released M4 revision 0003 and seed V1/M4 rows.
        await asyncio.to_thread(command.upgrade, cfg, "0003_m4_recheck_retention")

        temp_engine = create_async_engine(temp_url)
        try:
            grp_conv = uuid4()
            dm_conv = uuid4()
            prop_id = uuid4()
            now = datetime(2026, 12, 23, 10, 0, 0, tzinfo=UTC)
            async with temp_engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO groups (id, org_id, conversation_id, agent_sub) "
                        "VALUES ('grp-v1', 'org-12', :conv, 'org-12-assistant')"
                    ),
                    {"conv": grp_conv},
                )
                await conn.execute(
                    text(
                        "INSERT INTO runs (group_id, kind, activity_id, dedupe_key, sender, "
                        "payload, status, not_before) "
                        "VALUES ('grp-v1', 'activity_recheck', 101, 'recheck-1', 'core', "
                        "'{}'::jsonb, 'pending', :now)"
                    ),
                    {"now": now},
                )

            # Upgrade 0003 -> 0004 (head).
            await asyncio.to_thread(command.upgrade, cfg, "head")

            # Existing group run preserved, and new V2 tables & DM runs work.
            async with temp_engine.begin() as conn:
                run_row = (
                    await conn.execute(
                        text(
                            "SELECT group_id, personal_dm_user_id, kind FROM runs "
                            "WHERE dedupe_key = 'recheck-1'"
                        )
                    )
                ).one()
                assert run_row == ("grp-v1", None, "activity_recheck")

                await conn.execute(
                    text(
                        "INSERT INTO personal_dms (user_id, conversation_id, agent_sub) "
                        "VALUES ('u-pres-1', :conv, 'pa-u-pres-1')"
                    ),
                    {"conv": dm_conv},
                )
                await conn.execute(
                    text(
                        "INSERT INTO proposals "
                        "(id, owner_user_id, conversation_id, org_id, kind, title, summary, "
                        "expires_at) "
                        "VALUES (:pid, 'u-pres-1', :conv, 12, 'create_activity_bundle', "
                        "'Workshop', '1 session', :now)"
                    ),
                    {"pid": prop_id, "conv": dm_conv, "now": now},
                )
                await conn.execute(
                    text(
                        "INSERT INTO runs (group_id, personal_dm_user_id, kind, dedupe_key, "
                        "sender, payload, status, not_before) "
                        "VALUES (NULL, 'u-pres-1', 'personal_dm_turn', 'dm-run-1', "
                        "'human:u-pres-1', '{\"messages\": []}'::jsonb, 'pending', :now)"
                    ),
                    {"now": now},
                )

            # Non-destructive downgrade refuses while V2 rows exist!
            with pytest.raises((IntegrityError, DBAPIError)):
                await asyncio.to_thread(command.downgrade, cfg, "0003_m4_recheck_retention")

            # Cleaning V2 rows allows clean downgrade & re-upgrade on disposable DBs.
            async with temp_engine.begin() as conn:
                await conn.execute(text("DELETE FROM runs WHERE personal_dm_user_id IS NOT NULL"))
                await conn.execute(text("DELETE FROM proposals"))
                await conn.execute(text("DELETE FROM personal_dms"))

            await asyncio.to_thread(command.downgrade, cfg, "0003_m4_recheck_retention")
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


async def test_migration_0004_to_0005_upgrade_constraints_and_non_destructive_downgrade(
    db_url: str,
) -> None:
    """Verify real PostgreSQL 0004 -> 0005 upgrade, narrowed partial unique index, and downgrade."""
    parsed = make_url(db_url)
    temp_db = f"campusly_ai_mig5_{uuid4().hex[:10]}"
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

        await asyncio.to_thread(command.upgrade, cfg, "0004_v2_personal_assistant")
        temp_engine = create_async_engine(temp_url)
        try:
            dm_conv = uuid4()
            grp_conv = uuid4()
            self_prop_id = uuid4()
            now = datetime(2026, 12, 26, 10, 0, 0, tzinfo=UTC)
            async with temp_engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO groups (id, org_id, conversation_id, agent_sub) "
                        "VALUES ('grp-5', '12', :conv, 'org-12-assistant')"
                    ),
                    {"conv": grp_conv},
                )
                await conn.execute(
                    text(
                        "INSERT INTO personal_dms (user_id, conversation_id, agent_sub) "
                        "VALUES ('u-pres-5', :conv, 'pa-u-pres-5')"
                    ),
                    {"conv": dm_conv},
                )
                await conn.execute(
                    text(
                        "INSERT INTO proposals "
                        "(id, owner_user_id, conversation_id, org_id, kind, title, summary, "
                        "expires_at) "
                        "VALUES (:pid, 'u-pres-5', :conv, 12, 'create_activity_bundle', "
                        "'Self Draft', '1 session', :now)"
                    ),
                    {"pid": self_prop_id, "conv": dm_conv, "now": now},
                )

            # Upgrade 0004 -> 0005 (head).
            await asyncio.to_thread(command.upgrade, cfg, "head")

            async with temp_engine.begin() as conn:
                origin_val = (
                    await conn.execute(
                        text("SELECT origin FROM proposals WHERE id = :pid"),
                        {"pid": self_prop_id},
                    )
                ).scalar_one()
                assert origin_val == "self"

                # Multiple active member_request proposals coexist with active self proposal!
                for idx in range(2):
                    await conn.execute(
                        text(
                            "INSERT INTO proposals "
                            "(id, owner_user_id, conversation_id, org_id, origin, "
                            "requested_by_user_id, requested_by_name, request_reason, "
                            "source_proposal_id, kind, title, summary, expires_at) "
                            "VALUES (:pid, 'u-pres-5', :conv, 12, 'member_request', "
                            "'u-mem-1', 'Radha', 'Please approve', :src, "
                            "'publish_activity', 'Req', 'Summary', :now)"
                        ),
                        {
                            "pid": uuid4(),
                            "conv": dm_conv,
                            "src": f"src-prop-{idx}",
                            "now": now,
                        },
                    )

                # Knowledge client_key unique index + format check work.
                await conn.execute(
                    text(
                        "INSERT INTO knowledge_items "
                        "(org_id, group_id, topic, statement, status, source_kind, "
                        "author_sub, stated_at, client_key) "
                        "VALUES ('12', 'grp-5', 'Venue', 'Room B201', 'answer', 'manual', "
                        "'human:u-pres-5', :now, 'notice-kb-valid-1')"
                    ),
                    {"now": now},
                )

                # personal_dm_inbound_card run kind works with personal_dm_user_id set.
                await conn.execute(
                    text(
                        "INSERT INTO runs (group_id, personal_dm_user_id, kind, dedupe_key, "
                        "sender, payload, status, not_before) "
                        "VALUES (NULL, 'u-pres-5', 'personal_dm_inbound_card', 'card-1', "
                        "'core', '{}'::jsonb, 'pending', :now)"
                    ),
                    {"now": now},
                )

            # Second active 'self' proposal for same owner is STILL blocked!
            with pytest.raises(IntegrityError):
                async with temp_engine.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO proposals "
                            "(id, owner_user_id, conversation_id, org_id, origin, kind, "
                            "title, summary, expires_at) "
                            "VALUES (:pid, 'u-pres-5', :conv, 12, 'self', 'publish_activity', "
                            "'Dup Self', 'Dup', :now)"
                        ),
                        {"pid": uuid4(), "conv": dm_conv, "now": now},
                    )

            # Colon in knowledge client_key rejected by check constraint.
            with pytest.raises(IntegrityError):
                async with temp_engine.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO knowledge_items "
                            "(org_id, group_id, topic, statement, status, source_kind, "
                            "author_sub, stated_at, client_key) "
                            "VALUES ('12', 'grp-5', 'Bad', 'Colon', 'answer', 'manual', "
                            "'human:u-pres-5', :now, 'bad:colon')"
                        ),
                        {"now": now},
                    )

            # Duplicate (group_id, client_key) rejected by partial unique index.
            with pytest.raises(IntegrityError):
                async with temp_engine.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO knowledge_items "
                            "(org_id, group_id, topic, statement, status, source_kind, "
                            "author_sub, stated_at, client_key) "
                            "VALUES ('12', 'grp-5', 'Dup', 'Dup', 'answer', 'manual', "
                            "'human:u-pres-5', :now, 'notice-kb-valid-1')"
                        ),
                        {"now": now},
                    )

            # Non-destructive downgrade refuses while V3-M2 data exists!
            with pytest.raises((IntegrityError, DBAPIError)):
                await asyncio.to_thread(command.downgrade, cfg, "0004_v2_personal_assistant")

            # Clearing V3-M2 rows allows clean downgrade & re-upgrade on disposable DBs.
            async with temp_engine.begin() as conn:
                await conn.execute(text("DELETE FROM runs WHERE kind = 'personal_dm_inbound_card'"))
                await conn.execute(text("DELETE FROM proposals WHERE origin = 'member_request'"))
                await conn.execute(
                    text(
                        "UPDATE knowledge_items SET client_key = NULL WHERE client_key IS NOT NULL"
                    )
                )

            await asyncio.to_thread(command.downgrade, cfg, "0004_v2_personal_assistant")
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


async def test_migration_0005_to_0006_upgrade_constraints_and_non_destructive_downgrade(
    db_url: str,
) -> None:
    """Verify real PostgreSQL 0005 -> 0006 upgrade, check constraints, and safe downgrade."""
    parsed = make_url(db_url)
    temp_db = f"campusly_ai_mig6_{uuid4().hex[:10]}"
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

        await asyncio.to_thread(command.upgrade, cfg, "0005_v3_m2_command_center")
        temp_engine = create_async_engine(temp_url)
        try:
            dm_conv = uuid4()
            grp_conv = uuid4()
            now = datetime(2026, 12, 27, 8, 0, 0, tzinfo=UTC)
            async with temp_engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO groups (id, org_id, conversation_id, agent_sub) "
                        "VALUES ('grp-6', '12', :conv, 'org-12-assistant')"
                    ),
                    {"conv": grp_conv},
                )
                await conn.execute(
                    text(
                        "INSERT INTO personal_dms (user_id, conversation_id, agent_sub) "
                        "VALUES ('u-pres-6', :conv, 'pa-u-pres-6')"
                    ),
                    {"conv": dm_conv},
                )
                await conn.execute(
                    text(
                        "INSERT INTO runs (group_id, personal_dm_user_id, kind, dedupe_key, "
                        "sender, payload, status, not_before) "
                        "VALUES (NULL, 'u-pres-6', 'personal_dm_inbound_card', 'card-6', "
                        "'core', '{}'::jsonb, 'pending', :now)"
                    ),
                    {"now": now},
                )

            # Before 0006, personal_dm_notification is rejected by ck_runs_kind.
            with pytest.raises(IntegrityError):
                async with temp_engine.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO runs (group_id, personal_dm_user_id, kind, dedupe_key, "
                            "sender, payload, status, not_before) "
                            "VALUES (NULL, 'u-pres-6', 'personal_dm_notification', 'pre-notif', "
                            "'core', '{}'::jsonb, 'pending', :now)"
                        ),
                        {"now": now},
                    )

            # Upgrade 0005 -> 0006 (head).
            await asyncio.to_thread(command.upgrade, cfg, "head")

            # Existing 0005 row preserved AND personal_dm_notification works with DM user set.
            async with temp_engine.begin() as conn:
                existing_kind = (
                    await conn.execute(text("SELECT kind FROM runs WHERE dedupe_key = 'card-6'"))
                ).scalar_one()
                assert existing_kind == "personal_dm_inbound_card"

                await conn.execute(
                    text(
                        "INSERT INTO runs (group_id, personal_dm_user_id, kind, dedupe_key, "
                        "sender, payload, status, not_before) "
                        "VALUES (NULL, 'u-pres-6', 'personal_dm_notification', 'dm_notify:sae-1', "
                        "'core', '{\"headline\": \"Paused\"}'::jsonb, 'pending', :now)"
                    ),
                    {"now": now},
                )

            # ck_runs_target_scope rejects personal_dm_notification with missing user or group set.
            with pytest.raises(IntegrityError):
                async with temp_engine.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO runs (group_id, personal_dm_user_id, kind, dedupe_key, "
                            "sender, payload, status, not_before) "
                            "VALUES ('grp-6', NULL, 'personal_dm_notification', 'bad-grp-only', "
                            "'core', '{}'::jsonb, 'pending', :now)"
                        ),
                        {"now": now},
                    )

            with pytest.raises(IntegrityError):
                async with temp_engine.begin() as conn:
                    await conn.execute(
                        text(
                            "INSERT INTO runs (group_id, personal_dm_user_id, kind, dedupe_key, "
                            "sender, payload, status, not_before) "
                            "VALUES ('grp-6', 'u-pres-6', 'personal_dm_notification', 'bad-both', "
                            "'core', '{}'::jsonb, 'pending', :now)"
                        ),
                        {"now": now},
                    )

            # Non-destructive downgrade refuses while personal_dm_notification rows exist!
            with pytest.raises((IntegrityError, DBAPIError), match="personal_dm_notification"):
                await asyncio.to_thread(command.downgrade, cfg, "0005_v3_m2_command_center")

            # Clearing notification rows allows clean downgrade & re-upgrade on disposable DBs.
            async with temp_engine.begin() as conn:
                await conn.execute(text("DELETE FROM runs WHERE kind = 'personal_dm_notification'"))

            await asyncio.to_thread(command.downgrade, cfg, "0005_v3_m2_command_center")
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


async def test_migration_0006_to_0007_proposal_edit_meta(db_url: str) -> None:
    """Verify real PostgreSQL 0006 -> 0007 upgrade adds nullable `edit_meta` JSONB cleanly."""
    parsed = make_url(db_url)
    temp_db = f"campusly_ai_mig7_{uuid4().hex[:10]}"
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

        await asyncio.to_thread(command.upgrade, cfg, "0006_v3_scheduler_notifications")
        temp_engine = create_async_engine(temp_url)
        try:
            prop_id = uuid4()
            conv_id = uuid4()
            now = datetime(2027, 1, 1, 8, 0, 0, tzinfo=UTC)
            exp = datetime(2027, 1, 2, 8, 0, 0, tzinfo=UTC)
            async with temp_engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO proposals (id, owner_user_id, conversation_id, org_id, "
                        "org_name, current_revision, status, kind, title, summary, "
                        "preferred_variant, expires_at, created_at, updated_at) "
                        "VALUES (:id, 'u-mig-7', :conv, 1, 'CESS', 1, 'pending_approval', "
                        "'create_activity_bundle', 'Legacy Draft', 'Summary', 'draft', "
                        ":exp, :now, :now)"
                    ),
                    {"id": prop_id, "conv": conv_id, "exp": exp, "now": now},
                )
                await conn.execute(
                    text(
                        "INSERT INTO proposal_revisions (proposal_id, revision, status, title, "
                        "summary, actions, allowed_variants, preferred_variant, content_hashes, "
                        "created_at) VALUES (:pid, 1, 'pending_approval', 'Legacy Draft', "
                        "'Summary', '[]'::jsonb, '[\"draft\"]'::jsonb, 'draft', '{}'::jsonb, :now)"
                    ),
                    {"pid": prop_id, "now": now},
                )

            await asyncio.to_thread(command.upgrade, cfg, "head")

            async with temp_engine.begin() as conn:
                legacy_meta = (
                    await conn.execute(
                        text(
                            "SELECT edit_meta FROM proposal_revisions "
                            "WHERE proposal_id = :pid AND revision = 1"
                        ),
                        {"pid": prop_id},
                    )
                ).scalar_one()
                assert legacy_meta is None

                await conn.execute(
                    text(
                        "INSERT INTO proposal_revisions (proposal_id, revision, status, title, "
                        "summary, actions, allowed_variants, preferred_variant, content_hashes, "
                        "edit_meta, created_at) VALUES (:pid, 2, 'pending_approval', 'Patched', "
                        "'Summary', '[]'::jsonb, '[\"draft\"]'::jsonb, 'draft', '{}'::jsonb, "
                        "CAST(:meta AS jsonb), :now)"
                    ),
                    {
                        "pid": prop_id,
                        "meta": (
                            '{"edit_source":"user_patch","ai_baseline_revision":1,'
                            '"user_edited_paths":["actions[0].max_participants"]}'
                        ),
                        "now": now,
                    },
                )
                stored_meta = (
                    await conn.execute(
                        text(
                            "SELECT edit_meta FROM proposal_revisions "
                            "WHERE proposal_id = :pid AND revision = 2"
                        ),
                        {"pid": prop_id},
                    )
                ).scalar_one()
                assert stored_meta["edit_source"] == "user_patch"
                assert stored_meta["ai_baseline_revision"] == 1

            await asyncio.to_thread(command.downgrade, cfg, "0006_v3_scheduler_notifications")
            async with temp_engine.begin() as conn:
                cols = await conn.run_sync(
                    lambda sync_conn: {
                        c["name"] for c in inspect(sync_conn).get_columns("proposal_revisions")
                    }
                )
                assert "edit_meta" not in cols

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
