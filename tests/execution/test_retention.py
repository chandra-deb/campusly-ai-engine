"""Real-PostgreSQL tests for M4 retention sweeps, /readyz, /metrics, and migration 0003."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from campusly_ai.api.app import create_app
from campusly_ai.db.models import Group, ProcessedEvent, Run
from campusly_ai.execution.retention import sweep_retention
from campusly_ai.settings import Settings
from tests.keys import KeyPair

REPO_ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 12, 22, 14, 0, 0, tzinfo=UTC)


async def test_retention_sweep_deletes_expired_only_in_batches(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    sub_id = uuid4()
    old_ts = T0 - timedelta(days=20)
    fresh_ts = T0 - timedelta(days=5)

    async with session_factory() as session:
        async with session.begin():
            # 3 expired + 1 fresh processed_events
            for i in range(3):
                session.add(
                    ProcessedEvent(
                        subscription_id=sub_id,
                        event_id=uuid4(),
                        event_type="message.created.v1",
                        processed_at=old_ts + timedelta(minutes=i),
                    )
                )
            fresh_ev_id = uuid4()
            session.add(
                ProcessedEvent(
                    subscription_id=sub_id,
                    event_id=fresh_ev_id,
                    event_type="message.created.v1",
                    processed_at=fresh_ts,
                )
            )

            # 2 expired done + 1 expired failed + 1 fresh done + 1 old pending + 1 old running
            session.add_all(
                [
                    Run(
                        group_id=sample_group.id,
                        kind="question",
                        dedupe_key=f"q:old-done-{i}",
                        sender="human:u1",
                        payload={"messages": [], "maybe": False},
                        status="done",
                        not_before=old_ts,
                        created_at=old_ts,
                        updated_at=old_ts,
                    )
                    for i in range(2)
                ]
                + [
                    Run(
                        group_id=sample_group.id,
                        kind="question",
                        dedupe_key="q:old-failed",
                        sender="human:u1",
                        payload={"messages": [], "maybe": False},
                        status="failed",
                        not_before=old_ts,
                        created_at=old_ts,
                        updated_at=old_ts,
                    ),
                    Run(
                        group_id=sample_group.id,
                        kind="question",
                        dedupe_key="q:fresh-done",
                        sender="human:u1",
                        payload={"messages": [], "maybe": False},
                        status="done",
                        not_before=fresh_ts,
                        created_at=fresh_ts,
                        updated_at=fresh_ts,
                    ),
                    Run(
                        group_id=sample_group.id,
                        kind="question",
                        dedupe_key="q:old-pending",
                        sender="human:u1",
                        payload={"messages": [], "maybe": False},
                        status="pending",
                        not_before=old_ts,
                        created_at=old_ts,
                        updated_at=old_ts,
                    ),
                    Run(
                        group_id=sample_group.id,
                        kind="question",
                        dedupe_key="q:old-running",
                        sender="human:u1",
                        payload={"messages": [], "maybe": False},
                        status="running",
                        not_before=old_ts,
                        lease_token=uuid4(),
                        leased_until=T0 + timedelta(seconds=60),
                        created_at=old_ts,
                        updated_at=old_ts,
                    ),
                ]
            )

    # Retention < 8 days rejected (must exceed Messaging's 7-day F8 retention)
    with pytest.raises(ValueError):
        await sweep_retention(
            session_factory,
            now=T0,
            processed_events_retention_days=7,
            terminal_runs_retention_days=14,
        )

    # Multi-batch sweep (batch_size=2 deletes all 3 expired rows per table cleanly)
    summary = await sweep_retention(
        session_factory,
        now=T0,
        processed_events_retention_days=14,
        terminal_runs_retention_days=14,
        batch_size=2,
    )
    assert summary.processed_events_deleted == 3
    assert summary.terminal_runs_deleted == 3

    async with session_factory() as session:
        remaining_ev = list((await session.execute(select(ProcessedEvent))).scalars().all())
        remaining_runs = list((await session.execute(select(Run))).scalars().all())

    assert [e.event_id for e in remaining_ev] == [fresh_ev_id]
    assert {r.dedupe_key for r in remaining_runs} == {
        "q:fresh-done",
        "q:old-pending",
        "q:old-running",
    }


async def test_readyz_and_metrics_endpoints(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    core_keypair: tuple[KeyPair, Path],
) -> None:
    pair, _ = core_keypair
    app = create_app(
        settings,
        session_factory=session_factory,
        core_keys={pair.kid: pair.public_key},
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ai.test"
    ) as client:
        r_ready = await client.get("/readyz")
        assert r_ready.status_code == 200
        assert r_ready.json() == {"status": "ready"}

        r_metrics = await client.get("/metrics")
        assert r_metrics.status_code == 200
        assert "campusly_ai_runs_completed_total" in r_metrics.text
        assert "campusly_ai_draft_replies_total" in r_metrics.text


async def test_migration_0002_to_0003_upgrade_and_non_destructive_downgrade(db_url: str) -> None:
    """Verify real PostgreSQL 0002_leader_panel -> 0003_m4_recheck_retention upgrade/downgrade."""
    parsed = make_url(db_url)
    temp_db = f"campusly_ai_mig3_{uuid4().hex[:10]}"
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

        await asyncio.to_thread(command.upgrade, cfg, "0002_leader_panel")
        temp_engine = create_async_engine(temp_url)
        try:
            conv_id = uuid4()
            msg_id = uuid4()
            async with temp_engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO groups (id, org_id, conversation_id, agent_sub) "
                        "VALUES ('grp-m3', 'org-cess', :conv, 'org-cess-assistant')"
                    ),
                    {"conv": conv_id},
                )
                await conn.execute(
                    text(
                        "INSERT INTO escalations "
                        "(group_id, kind, message_id, message_seq, topic, status) "
                        "VALUES ('grp-m3', 'question', :mid, 3, 'laptop', 'open')"
                    ),
                    {"mid": msg_id},
                )

            await asyncio.to_thread(command.upgrade, cfg, "head")

            async with temp_engine.begin() as conn:
                row = (
                    await conn.execute(
                        text("SELECT origin, conflict_key FROM escalations WHERE group_id='grp-m3'")
                    )
                ).one()
                assert row[0] == "chat"
                assert row[1] is None

                # Insert M4 activity_recheck run & escalation
                await conn.execute(
                    text(
                        "INSERT INTO runs "
                        "(group_id, kind, activity_id, dedupe_key, sender, payload, not_before) "
                        "VALUES ('grp-m3', 'activity_recheck', 101, 'rk-1', 'core', "
                        "'{}'::jsonb, now())"
                    )
                )
                await conn.execute(
                    text(
                        "INSERT INTO escalations "
                        "(group_id, kind, origin, conflict_key, message_id, message_seq, "
                        "activity_id, topic, status) "
                        "VALUES ('grp-m3', 'conflict', 'activity_recheck', 'recheck:101:abc', "
                        ":mid2, 0, 101, 'venue', 'open')"
                    ),
                    {"mid2": uuid4()},
                )

            # Non-destructive downgrade refuses while M4 rows exist
            with pytest.raises((IntegrityError, DBAPIError)):
                await asyncio.to_thread(command.downgrade, cfg, "0002_leader_panel")

            # After removing M4 rows, clean downgrade & re-upgrade succeeds
            async with temp_engine.begin() as conn:
                await conn.execute(
                    text("DELETE FROM escalations WHERE origin = 'activity_recheck'")
                )
                await conn.execute(text("DELETE FROM runs WHERE kind = 'activity_recheck'"))
            await asyncio.to_thread(command.downgrade, cfg, "0002_leader_panel")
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
