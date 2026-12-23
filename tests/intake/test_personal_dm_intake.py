"""Tests for concurrent multi-principal F8 intake, DM coalescing, serialization, and 410 resync."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.models import GroupContext, PublicActivity
from campusly_ai.core.v2_models import OrganizerContext, OrganizerOrgContext
from campusly_ai.db.models import Group, PersonalDm, Run
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import (
    claim_next,
    complete,
    enqueue_personal_dm_turn,
    enqueue_question,
)
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.messaging.models import ChatMessage
from campusly_ai.settings import Settings
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway

T0 = datetime(2026, 12, 23, 6, 0, 0, tzinfo=UTC)


def _make_deps(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    fake_core: FakeCore,
    fake_msg: FakeMessaging,
) -> Deps:
    core = CoreClient(
        httpx.AsyncClient(transport=fake_core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    tokens = AgentTokenCache(core.agent_credential)
    return Deps(
        settings=settings,
        session_factory=session_factory,
        core=core,
        tokens=tokens,
        http=httpx.AsyncClient(transport=fake_msg.transport),
        gateway=FakeGateway(),
        clock=lambda: fake_msg.now,
    )


async def test_concurrent_multi_principal_f8_consumes_groups_and_personal_dms(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)

    grp_conv = uuid4()
    dm1_conv = uuid4()
    dm2_conv = uuid4()
    fake_msg.add_group(grp_conv, {"human:u-student", "agent:org-12-assistant"})
    fake_msg.add_group(dm1_conv, {"human:u-pres-1", "agent:pa-u-pres-1"}, kind="direct")
    fake_msg.add_group(dm2_conv, {"human:u-pres-2", "agent:pa-u-pres-2"}, kind="direct")

    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-1",
                        org_id="org-12",
                        conversation_id=grp_conv,
                        agent_sub="org-12-assistant",
                    ),
                    PersonalDm(
                        user_id="u-pres-1",
                        conversation_id=dm1_conv,
                        agent_sub="pa-u-pres-1",
                    ),
                    PersonalDm(
                        user_id="u-pres-2",
                        conversation_id=dm2_conv,
                        agent_sub="pa-u-pres-2",
                    ),
                ]
            )

    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-12",
            conversation_id=grp_conv,
            leaders=[],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-12", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()

    # Bootstrap subscriptions before posting
    assert await consumer.consume_all(deps, now=T0) == 0

    # Revoke u-pres-2 -> must fail closed on pa-u-pres-2 without breaking grp-1 or u-pres-1!
    fake_core.revoked_users.add("u-pres-2")

    fake_msg.post(grp_conv, "human:u-student", "Where is Code Sprint held?")
    # Rapid multi-bubble messages in u-pres-1's DM should coalesce into ONE run!
    fake_msg.post(dm1_conv, "human:u-pres-1", "Hey")
    fake_msg.post(dm1_conv, "human:u-pres-1", "make a workshop Friday 2-5pm.")
    # Agent's own message in DM must never enqueue a run!
    fake_msg.post(dm1_conv, "agent:pa-u-pres-1", "Sure!")

    handled = await consumer.consume_all(deps, now=T0)
    assert handled == 4  # 1 group msg + 3 dm1 msgs; dm2 safely skipped on 403 permission_denied

    async with session_factory() as session:
        runs = list((await session.execute(select(Run).order_by(Run.id.asc()))).scalars().all())
        dm1 = (
            await session.execute(select(PersonalDm).where(PersonalDm.user_id == "u-pres-1"))
        ).scalar_one()

    assert dm1.cursor_seq == 3
    q_runs = [r for r in runs if r.kind == "question"]
    dm_runs = [r for r in runs if r.kind == "personal_dm_turn"]
    assert len(q_runs) == 1
    assert len(dm_runs) == 1
    assert dm_runs[0].personal_dm_user_id == "u-pres-1"
    assert len(dm_runs[0].payload["messages"]) == 2


async def test_per_dm_serialization_and_parallel_isolation_with_groups(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify claim_next serializes per DM and runs distinct DMs + groups concurrently."""
    grp_conv = uuid4()
    dm1_conv = uuid4()
    dm2_conv = uuid4()
    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-1",
                        org_id="org-12",
                        conversation_id=grp_conv,
                        agent_sub="org-12-assistant",
                    ),
                    PersonalDm(
                        user_id="u-pres-1",
                        conversation_id=dm1_conv,
                        agent_sub="pa-u-pres-1",
                    ),
                    PersonalDm(
                        user_id="u-pres-2",
                        conversation_id=dm2_conv,
                        agent_sub="pa-u-pres-2",
                    ),
                ]
            )
            m1 = ChatMessage(
                id=uuid4(), seq=1, sender="human:u-pres-1", text="First prompt.", created_at=T0
            )
            m2 = ChatMessage(
                id=uuid4(), seq=1, sender="human:u-pres-2", text="Other org prompt.", created_at=T0
            )
            mg = ChatMessage(
                id=uuid4(), seq=1, sender="human:u-stud", text="Where is it?", created_at=T0
            )
            await enqueue_personal_dm_turn(session, "u-pres-1", m1, now=T0, coalesce_seconds=0)
            await enqueue_personal_dm_turn(session, "u-pres-2", m2, now=T0, coalesce_seconds=0)
            await enqueue_question(session, "grp-1", mg, maybe=False, now=T0, coalesce_seconds=0)

    lease1 = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease1 is not None and lease1.personal_dm_user_id == "u-pres-1"

    # Enqueue a second run for u-pres-1 while first is running -> must NOT be claimed yet!
    async with session_factory() as session:
        async with session.begin():
            m1b = ChatMessage(
                id=uuid4(), seq=2, sender="human:u-pres-1", text="Second prompt.", created_at=T0
            )
            await enqueue_personal_dm_turn(session, "u-pres-1", m1b, now=T0, coalesce_seconds=0)

    # Distinct DM (u-pres-2) and group (grp-1) CAN both be claimed in parallel!
    lease2 = await claim_next(session_factory, now=T0, lease_seconds=60)
    lease3 = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease2 is not None and lease2.personal_dm_user_id == "u-pres-2"
    assert lease3 is not None and lease3.group_id == "grp-1"

    # Nothing else claimable while u-pres-1's first run is still leased
    assert await claim_next(session_factory, now=T0, lease_seconds=60) is None

    # Completing u-pres-1's first run unblocks its second run immediately
    async with session_factory() as session:
        async with session.begin():
            await complete(session, lease1, now=T0)
    lease4 = await claim_next(session_factory, now=T0, lease_seconds=60)
    assert lease4 is not None and lease4.personal_dm_user_id == "u-pres-1"


async def test_personal_dm_f8_410_cursor_expired_zero_gap_and_redaction_resync(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify M4a-grade 410 cursor_expired recovery + redaction retraction on personal_dms."""
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    dm_conv = uuid4()
    agent_sub = "pa-u-pres-1"
    fake_msg.add_group(dm_conv, {"human:u-pres-1", f"agent:{agent_sub}"}, kind="direct")
    fake_core.add_organizer(
        OrganizerContext(
            user_id="u-pres-1",
            name="Chandra",
            eligible=True,
            is_admin=False,
            default_timezone="Asia/Shanghai",
            organizations=[
                OrganizerOrgContext(
                    org_id=12,
                    name="CESS",
                    role="PRESIDENT",
                    is_acting=False,
                    powers=["personal_assistant.use"],
                )
            ],
        )
    )

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(
                    user_id="u-pres-1",
                    conversation_id=dm_conv,
                    agent_sub=agent_sub,
                )
            )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # 1. Message 1 arrives normally, queued with coalesce window so still pending.
    fake_msg.post(dm_conv, "human:u-pres-1", "Draft a seminar")
    assert await consumer.consume_all(deps, now=T0) == 1

    # 2. Simulate outage: Message 1 redacted, Message 2 posted, F8 trims past scan_seq -> 410!
    fake_msg.redact(dm_conv, 1)
    fake_msg.post(dm_conv, "human:u-pres-1", "Show today's attendance report.")
    fake_msg.trim_events(fake_msg._last_event_seq)  # noqa: SLF001

    # Consume triggers 410 -> sets needs_resync=True -> scans missed redaction (cancels msg 1!) ->
    # ingests msg 2 -> resets subscription -> clears needs_resync=False!
    processed = await consumer.consume_all(deps, now=T0 + timedelta(seconds=10))
    assert processed >= 1

    async with session_factory() as session:
        dm = (
            await session.execute(select(PersonalDm).where(PersonalDm.user_id == "u-pres-1"))
        ).scalar_one()
        runs = list((await session.execute(select(Run).order_by(Run.id.asc()))).scalars().all())

    assert dm.needs_resync is False
    assert dm.cursor_seq == 2
    # Run 1 (redacted msg 1) was cancelled (`done` with empty messages); Run 2 has msg 2!
    assert runs[0].status == "done"
    assert runs[0].payload["messages"] == []
    assert runs[1].status == "pending"
    assert runs[1].payload["messages"][0]["text"] == "Show today's attendance report."

    # 3. Verify needs_resync=True blocks claim_next on personal_dm_turn!
    await consumer._set_needs_resync(deps, [], ["u-pres-1"], value=True)  # noqa: SLF001
    claimed_while_resync = await claim_next(
        session_factory, now=T0 + timedelta(seconds=60), lease_seconds=60
    )
    assert claimed_while_resync is None

    # Clearing needs_resync allows claiming msg 2 immediately.
    await consumer._set_needs_resync(deps, [], ["u-pres-1"], value=False)  # noqa: SLF001
    lease = await claim_next(session_factory, now=T0 + timedelta(seconds=60), lease_seconds=60)
    assert lease is not None and lease.personal_dm_user_id == "u-pres-1"


async def test_f8_semaphore_bounds_parallel_agent_consumption(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Verify consume_all bounds concurrent principal consumption by f8_max_concurrency."""
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)

    async with session_factory() as session:
        async with session.begin():
            for i in range(6):
                cid = uuid4()
                uid = f"u-pres-{i}"
                sub = f"pa-{uid}"
                fake_msg.add_group(cid, {f"human:{uid}", f"agent:{sub}"}, kind="direct")
                session.add(PersonalDm(user_id=uid, conversation_id=cid, agent_sub=sub))

    bounded_settings = settings.model_copy(update={"f8_max_concurrency": 3})
    deps = _make_deps(bounded_settings, session_factory, fake_core, fake_msg)

    active = 0
    max_active = 0

    class _TrackedConsumer(F8Consumer):
        async def consume_agent(self, agent_sub: str, d: Deps, *, now: datetime) -> int:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
            return 1

    consumer = _TrackedConsumer()
    total = await consumer.consume_all(deps, now=T0)
    assert total == 6
    assert 2 <= max_active <= 3


async def test_f8_410_permission_denied_aborts_before_reset_and_backs_off(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Revoked organizer during 410 resync must NOT reset subscription, crash, or hammer Core."""
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    dm_conv = uuid4()
    agent_sub = "pa-u-pres-1"
    fake_msg.add_group(dm_conv, {"human:u-pres-1", f"agent:{agent_sub}"}, kind="direct")

    async with session_factory() as session:
        async with session.begin():
            session.add(
                PersonalDm(
                    user_id="u-pres-1",
                    conversation_id=dm_conv,
                    agent_sub=agent_sub,
                )
            )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # Message 1 queued, then F8 trims past scan_seq -> triggers 410 cursor_expired.
    fake_msg.post(dm_conv, "human:u-pres-1", "Draft event")
    assert await consumer.consume_all(deps, now=T0) == 1
    fake_msg.trim_events(fake_msg._last_event_seq)  # noqa: SLF001

    # Revoke organizer right as 410 hits (token cache invalidated so redaction scan hits 403!).
    fake_core.revoked_users.add("u-pres-1")
    deps.tokens.invalidate(agent_sub)
    reset_calls_before = sum(1 for _, path in fake_msg.requests if path.endswith("/reset"))

    handled = await consumer.consume_all(deps, now=T0 + timedelta(seconds=5))
    assert handled == 0

    # Subscription MUST NOT have been reset!
    reset_calls_after = sum(1 for _, path in fake_msg.requests if path.endswith("/reset"))
    assert reset_calls_after == reset_calls_before

    # Immediate next poll within backoff window does NOT hammer Core credential endpoint!
    cred_calls_before = sum(
        1 for path, _ in fake_core.recorded_scopes if path.endswith("/credential")
    )
    assert await consumer.consume_all(deps, now=T0 + timedelta(seconds=10)) == 0
    cred_calls_after = sum(
        1 for path, _ in fake_core.recorded_scopes if path.endswith("/credential")
    )
    assert cred_calls_after == cred_calls_before
