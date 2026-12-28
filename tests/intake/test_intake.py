"""Tests for F8 durable consumer intake (primary) and cursor poller fallback."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.models import GroupContext, Leader, PublicActivity
from campusly_ai.db.models import Escalation, Group, ProcessedEvent, Run
from campusly_ai.deps import Deps
from campusly_ai.intake.f8_consumer import F8Consumer
from campusly_ai.intake.poller import poll_group
from campusly_ai.knowledge.store import active_items, add_item, open_escalation
from campusly_ai.settings import Settings
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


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


async def test_f8_multi_room_subscription_enqueues_and_deduplicates(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv1, conv2 = uuid4(), uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv1, {"human:u1", "human:chandra", f"agent:{agent_sub}"})
    fake_msg.add_group(conv2, {"human:u2", "human:chandra", f"agent:{agent_sub}"})

    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-1",
                        org_id="org-cess",
                        conversation_id=conv1,
                        agent_sub=agent_sub,
                        mode="auto",
                    ),
                    Group(
                        id="grp-2",
                        org_id="org-cess",
                        conversation_id=conv2,
                        agent_sub=agent_sub,
                        mode="mention_only",
                    ),
                ]
            )

    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv1,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_group(
        GroupContext(
            group_id="grp-2",
            org_id="org-cess",
            conversation_id=conv2,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint 2026", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # Complete question in grp-1 -> short coalesce window (0.8s)
    fake_msg.post(conv1, "human:u1", "Do we need a laptop?")
    # Unmentioned question in mention_only grp-2 -> ignored
    fake_msg.post(conv2, "human:u2", "What time is lunch?")

    handled = await consumer.consume_all(deps, now=T0)
    assert handled == 2

    async with session_factory() as session:
        runs = list((await session.execute(select(Run))).scalars().all())
        events = list((await session.execute(select(ProcessedEvent))).scalars().all())
    assert len(runs) == 1
    assert runs[0].group_id == "grp-1"
    assert runs[0].not_before == T0 + timedelta(seconds=settings.coalesce_complete_seconds)
    assert len(events) == 2

    # Next consume returns 0 (already acked)
    assert await consumer.consume_all(deps, now=T0) == 0


async def test_f8_redaction_cancels_pending_run_and_retracts_knowledge(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv, {"human:u1", "human:chandra", f"agent:{agent_sub}"})

    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id="grp-1",
                    org_id="org-cess",
                    conversation_id=conv,
                    agent_sub=agent_sub,
                )
            )
    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # Leader posts a message -> remembered -> then recalled within 30s!
    leader_msg = fake_msg.post(conv, "human:chandra", "Wrong room B999")
    await consumer.consume_all(deps, now=T0)

    async with session_factory() as session:
        async with session.begin():
            await add_item(
                session,
                "grp-1",
                org_id="org-cess",
                activity_id=101,
                topic="venue",
                statement="Room B999",
                status="answer",
                source=leader_msg,
                stated_at=leader_msg.created_at,
            )

    fake_msg.redact(conv, leader_msg.seq)
    await consumer.consume_all(deps, now=T0 + timedelta(seconds=5))

    async with session_factory() as session:
        assert await active_items(session, "grp-1") == []
        runs = list((await session.execute(select(Run))).scalars().all())
    assert runs[0].status == "done"


async def test_f8_unknown_event_ignored_lifecycle_and_cursor_expired_recovery(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv, {"human:u1", "human:chandra", f"agent:{agent_sub}"})

    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id="grp-1",
                    org_id="org-cess",
                    conversation_id=conv,
                    agent_sub=agent_sub,
                )
            )
    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    # Unknown future event type -> ignored & acked without crash
    fake_msg.inject_unknown_event(conv, "reaction.added.v2", target_principal=f"agent:{agent_sub}")
    assert await consumer.consume_all(deps, now=T0) == 1

    # Simulate 7-day retention trim -> 410 cursor_expired -> resyncs history + resets!
    fake_msg.post(conv, "human:u1", "Where is Code Sprint held?")
    fake_msg.trim_events(999)
    resynced = await consumer.consume_all(deps, now=T0)
    assert resynced == 1

    async with session_factory() as session:
        runs = list((await session.execute(select(Run))).scalars().all())
    assert len(runs) == 1 and runs[0].kind == "question"

    # Conversation deleted lifecycle event removes local group
    fake_msg.delete_group(conv)
    await consumer.consume_all(deps, now=T0)
    async with session_factory() as session:
        assert (await session.execute(select(Group).where(Group.id == "grp-1"))).first() is None


async def test_f8_core_outage_nacks_and_retries_without_losing_event(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv, {"human:u1", f"agent:{agent_sub}"})

    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(id="grp-1", org_id="org-cess", conversation_id=conv, agent_sub=agent_sub)
            )
    fake_core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    fake_msg.post(conv, "human:u1", "Do we need a laptop?")
    fake_core.fail_next(503)
    assert await consumer.consume_all(deps, now=T0) == 0

    # Advance past retry_after_ms (2s) -> retried and succeeds!
    fake_msg.advance_time(3)
    assert await consumer.consume_all(deps, now=fake_msg.now) == 1


async def test_poller_fallback_pages_floor_pause_off_and_rate_limit(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    limited_settings = settings.model_copy(update={"question_runs_per_hour": 3})
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv, {"human:u1", "human:chandra", f"agent:{agent_sub}"})

    # Pre-join messages 1..10 should never be read because agent_joined_seq=10
    for i in range(1, 11):
        fake_msg.post(conv, "human:u1", f"Old question {i}?")

    async with session_factory() as session:
        async with session.begin():
            session.add(
                Group(
                    id="grp-poll",
                    org_id="org-cess",
                    conversation_id=conv,
                    agent_sub=agent_sub,
                    agent_joined_seq=10,
                    cursor_seq=10,
                )
            )
    fake_core.add_group(
        GroupContext(
            group_id="grp-poll",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    # Pause, blocked question, resume, leader chatter, and 4 questions (capped at 3/hour)
    fake_msg.post(conv, "human:chandra", "@assistant pause for 1 hour")
    fake_msg.post(conv, "human:u1", "Should be ignored while paused?")
    fake_msg.post(conv, "human:chandra", "@assistant resume")
    fake_msg.post(conv, "human:chandra", "thanks")
    for idx in range(4):
        fake_msg.post(conv, f"human:s{idx}", f"Do we need a laptop for session {idx}?")

    deps = _make_deps(limited_settings, session_factory, fake_core, fake_msg)
    count = await poll_group("grp-poll", deps, now=T0)
    assert count == 8

    async with session_factory() as session:
        grp = (await session.execute(select(Group).where(Group.id == "grp-poll"))).scalar_one()
        runs = list((await session.execute(select(Run))).scalars().all())
    assert grp.cursor_seq == 18
    assert grp.paused_until is None
    # Capped at 3 question runs/hour, zero leader chatter runs!
    assert len(runs) == 3
    assert all(r.kind == "question" for r in runs)


async def test_f8_redaction_closes_sibling_org_conflict_as_retracted(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    fake_msg = FakeMessaging(now=T0)
    fake_core = FakeCore(now=T0)
    conv_a, conv_b = uuid4(), uuid4()
    agent_sub = "org-cess-assistant"
    fake_msg.add_group(conv_a, {"human:chandra", f"agent:{agent_sub}"})
    fake_msg.add_group(conv_b, {"human:lin", f"agent:{agent_sub}"})

    async with session_factory() as session:
        async with session.begin():
            session.add_all(
                [
                    Group(
                        id="grp-a",
                        org_id="org-cess",
                        conversation_id=conv_a,
                        agent_sub=agent_sub,
                    ),
                    Group(
                        id="grp-b",
                        org_id="org-cess",
                        conversation_id=conv_b,
                        agent_sub=agent_sub,
                    ),
                ]
            )
    for gid, conv, leader in [
        ("grp-a", conv_a, Leader(sub="chandra", name="Chandra")),
        ("grp-b", conv_b, Leader(sub="lin", name="Shiva")),
    ]:
        fake_core.add_group(
            GroupContext(
                group_id=gid,
                org_id="org-cess",
                conversation_id=conv,
                leaders=[leader],
                activity_ids=[101],
            )
        )
    fake_core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    deps = _make_deps(settings, session_factory, fake_core, fake_msg)
    consumer = F8Consumer()
    await consumer.ensure_subscription(agent_sub, deps)

    msg_a = fake_msg.post(conv_a, "human:chandra", "Java is fine")
    msg_b = fake_msg.post(conv_b, "human:lin", "Python only")
    await consumer.consume_all(deps, now=T0)

    async with session_factory() as session:
        async with session.begin():
            k_a = await add_item(
                session,
                "grp-a",
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Java is fine",
                status="answer",
                source=msg_a,
                stated_at=msg_a.created_at,
            )
            k_b = await add_item(
                session,
                "grp-b",
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Python only",
                status="answer",
                source=msg_b,
                stated_at=msg_b.created_at,
            )
            conf, _ = await open_escalation(
                session,
                "grp-b",
                kind="conflict",
                message=msg_b,
                topic="language",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[k_a.id, k_b.id],
            )
            conf_id = conf.id

    fake_msg.redact(conv_a, msg_a.seq)
    await consumer.consume_all(deps, now=T0 + timedelta(seconds=10))

    async with session_factory() as session:
        refreshed = (
            await session.execute(select(Escalation).where(Escalation.id == conf_id))
        ).scalar_one()
        assert refreshed.status == "closed"
        assert refreshed.closed_reason == "retracted"
        assert await active_items(session, "grp-a") == []
        assert len(await active_items(session, "grp-b")) == 1
