"""Tests for PostgreSQL-backed leased and fenced run queue."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.db.models import Group, Run
from campusly_ai.execution.queue import (
    cancel_pending_message,
    claim_next,
    complete,
    enqueue_leader_statement,
    enqueue_question,
    fail,
)
from campusly_ai.messaging.models import ChatMessage

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def make_msg(seq: int, sender: str, text: str, *, msg_id: UUID | None = None) -> ChatMessage:
    return ChatMessage(
        id=msg_id or uuid4(),
        seq=seq,
        sender=sender,
        created_at=T0 + timedelta(seconds=seq),
        text=text,
    )


async def test_coalesces_same_sender(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            a = await enqueue_question(
                session,
                sample_group.id,
                make_msg(1, "human:u1", "do we"),
                maybe=True,
                now=T0,
                coalesce_seconds=4,
            )
            b = await enqueue_question(
                session,
                sample_group.id,
                make_msg(2, "human:u1", "need a laptop?"),
                maybe=False,
                now=T0 + timedelta(seconds=2),
                coalesce_seconds=4,
            )
    assert a is not None and a == b

    # Too early at T0 + 5s (second enqueue pushed not_before to T0 + 6s)
    early = await claim_next(session_factory, now=T0 + timedelta(seconds=5), lease_seconds=60)
    assert early is None

    lease = await claim_next(session_factory, now=T0 + timedelta(seconds=6), lease_seconds=60)
    assert lease is not None
    assert [m.seq for m in lease.messages] == [1, 2]
    assert lease.maybe is False


async def test_other_sender_gets_own_run(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            a = await enqueue_question(
                session,
                sample_group.id,
                make_msg(1, "human:u1", "venue?"),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )
            b = await enqueue_question(
                session,
                sample_group.id,
                make_msg(2, "human:u2", "deadline?"),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )
    assert a is not None and b is not None and a != b


async def test_duplicate_message_ignored(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    shared_id = uuid4()
    async with session_factory() as session:
        async with session.begin():
            first = await enqueue_question(
                session,
                sample_group.id,
                make_msg(1, "human:u1", "venue?", msg_id=shared_id),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )
            dup = await enqueue_question(
                session,
                sample_group.id,
                make_msg(1, "human:u1", "venue?", msg_id=shared_id),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )
    assert first is not None and dup is None


async def test_one_running_run_per_group_other_group_parallel(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    group2 = Group(
        id="grp-2",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add(group2)
            await enqueue_question(
                session,
                sample_group.id,
                make_msg(1, "human:u1", "q1?"),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )
            await enqueue_question(
                session,
                sample_group.id,
                make_msg(2, "human:u2", "q2?"),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )
            await enqueue_question(
                session,
                group2.id,
                make_msg(1, "human:u3", "q3?"),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )

    lease1 = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease1 is not None and lease1.group_id == sample_group.id

    # Second claim skips sample_group (still running) and claims group2 in parallel!
    lease2 = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease2 is not None and lease2.group_id == group2.id

    # Third claim sees both groups busy.
    lease3 = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease3 is None


async def test_expired_lease_reclaimed_and_stale_complete_fenced(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await enqueue_leader_statement(
                session, sample_group.id, make_msg(1, "human:leader1", "Room is B201"), now=T0
            )

    old_lease = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert old_lease is not None and old_lease.attempts == 1

    new_lease = await claim_next(session_factory, now=T0 + timedelta(seconds=61), lease_seconds=60)
    assert new_lease is not None
    assert new_lease.run_id == old_lease.run_id
    assert new_lease.token != old_lease.token
    assert new_lease.attempts == 2

    async with session_factory() as session:
        async with session.begin():
            assert await complete(session, old_lease, now=T0 + timedelta(seconds=62)) is False
            assert await complete(session, new_lease, now=T0 + timedelta(seconds=62)) is True


async def test_fail_backs_off_then_fails(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            await enqueue_question(
                session,
                sample_group.id,
                make_msg(1, "human:u1", "venue?"),
                maybe=False,
                now=T0,
                coalesce_seconds=0,
            )

    lease1 = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease1 is not None
    async with session_factory() as session:
        async with session.begin():
            ok = await fail(session, lease1, category="core_unavailable", now=T0, max_attempts=2)
    assert ok is True

    # Backoff for attempt 1 is 2s
    early = await claim_next(session_factory, now=T0 + timedelta(seconds=1), lease_seconds=60)
    assert early is None
    lease2 = await claim_next(session_factory, now=T0 + timedelta(seconds=2), lease_seconds=60)
    assert lease2 is not None and lease2.attempts == 2

    async with session_factory() as session:
        async with session.begin():
            await fail(
                session,
                lease2,
                category="core_unavailable",
                now=T0 + timedelta(seconds=2),
                max_attempts=2,
            )
    async with session_factory() as session:
        run = (await session.execute(select(Run).where(Run.id == lease2.run_id))).scalar_one()
    assert run.status == "failed"
    assert run.last_error == "core_unavailable"


async def test_cancel_pending_message_and_delete_group_cascade(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    m1 = make_msg(1, "human:u1", "recalled question?")
    m2 = make_msg(2, "human:u2", "kept question?")
    async with session_factory() as session:
        async with session.begin():
            await enqueue_question(
                session, sample_group.id, m1, maybe=False, now=T0, coalesce_seconds=5
            )
            await enqueue_question(
                session, sample_group.id, m2, maybe=False, now=T0, coalesce_seconds=5
            )
            changed = await cancel_pending_message(
                session, sample_group.id, m1.id, now=T0 + timedelta(seconds=1)
            )
    assert changed is True

    # m1's run is now done and skipped; only m2 is claimed.
    lease = await claim_next(session_factory, now=T0 + timedelta(seconds=6), lease_seconds=60)
    assert lease is not None and lease.messages[0].id == m2.id

    async with session_factory() as session:
        async with session.begin():
            await session.execute(delete(Group).where(Group.id == sample_group.id))
    async with session_factory() as session:
        remaining = (await session.execute(select(Run))).scalars().all()
    assert remaining == []
