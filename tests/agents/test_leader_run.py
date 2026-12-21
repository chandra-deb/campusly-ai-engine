"""Tests for run_leader_statement (knowledge extraction, conflicts, silent closure)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.decisions import (
    ConflictFinding,
    KnowledgeChange,
    KnowledgeDecision,
)
from campusly_ai.agents.leader_run import run_leader_statement
from campusly_ai.core.client import CoreClient
from campusly_ai.core.credentials import AgentTokenCache
from campusly_ai.core.models import GroupContext, Leader, PublicActivity
from campusly_ai.db.models import Escalation, Group
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import Lease
from campusly_ai.knowledge.store import active_items, add_item, open_escalation, open_escalations
from campusly_ai.settings import Settings
from tests.fakes.core import FakeCore
from tests.fakes.messaging import FakeMessaging
from tests.fakes.model import FakeGateway

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def _deps(
    settings: Settings,
    sf: async_sessionmaker[AsyncSession],
    core: FakeCore,
    msg: FakeMessaging,
    gw: FakeGateway,
) -> Deps:
    core_client = CoreClient(
        httpx.AsyncClient(transport=core.transport),
        "http://core.test",
        lambda scopes: " ".join(scopes),
    )
    return Deps(
        settings=settings,
        session_factory=sf,
        core=core_client,
        tokens=AgentTokenCache(core_client.agent_credential),
        http=httpx.AsyncClient(transport=msg.transport),
        gateway=gw,
        clock=lambda: msg.now,
    )


async def test_leader_announcement_pending_resolved_silently_without_closed_loop(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    core, msg = FakeCore(now=T0), FakeMessaging(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    group = Group(id="grp-1", org_id="org-cess", conversation_id=conv, agent_sub=agent_sub)
    async with session_factory() as session:
        async with session.begin():
            session.add(group)
    msg.add_group(conv, {"human:u1", "human:chandra", f"agent:{agent_sub}"})
    core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    q_msg = msg.post(conv, "human:u1", "When do we get certificates?")
    l_pending = msg.post(conv, "human:chandra", "Certificates depend on teacher")
    async with session_factory() as session:
        async with session.begin():
            pending_item = await add_item(
                session,
                group.id,
                org_id="org-cess",
                activity_id=101,
                topic="certificate",
                statement="Waiting on teacher",
                status="pending",
                source=l_pending,
                stated_at=l_pending.created_at,
            )
            esc, _ = await open_escalation(
                session,
                group.id,
                kind="question",
                message=q_msg,
                topic="certificate",
                activity_id=101,
                asker_sub="u1",
            )

    msg.advance_time(60)
    l_answer = msg.post(conv, "human:chandra", "Certificates ready Friday at B201")
    gw = FakeGateway(
        knowledge=[
            KnowledgeDecision(
                changes=[
                    KnowledgeChange(
                        action="resolve_pending",
                        topic="certificate",
                        statement="Certificates ready Friday at B201",
                        status="answer",
                        activity_id=101,
                        target_item_id=pending_item.id,
                    )
                ],
                answers_escalation_ids=[esc.id],
            )
        ]
    )
    deps = _deps(settings, session_factory, core, msg, gw)
    await run_leader_statement(
        Lease(1, uuid4(), group.id, "leader_statement", [l_answer], False, 1),
        deps,
        now=msg.now,
    )

    async with session_factory() as session:
        items = await active_items(session, group.id)
        closed_esc = (
            await session.execute(select(Escalation).where(Escalation.id == esc.id))
        ).scalar_one()

    assert len(items) == 1
    assert items[0].status == "answer"
    assert items[0].org_id == "org-cess"
    assert items[0].stated_at == l_answer.created_at
    assert closed_esc.status == "closed" and closed_esc.closed_reason == "answered"
    # ZERO closed-loop bot replies posted!
    assert [m for m in msg.messages(conv) if m.kind == "agent"] == []


async def test_core_conflict_stored_separately_and_demoted_leader_ignored(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    core, msg = FakeCore(now=T0), FakeMessaging(now=T0)
    conv = uuid4()
    agent_sub = "org-cess-assistant"
    group = Group(id="grp-1", org_id="org-cess", conversation_id=conv, agent_sub=agent_sub)
    async with session_factory() as session:
        async with session.begin():
            session.add(group)
    msg.add_group(conv, {"human:chandra", "human:exleader", f"agent:{agent_sub}"})
    core.add_group(
        GroupContext(
            group_id="grp-1",
            org_id="org-cess",
            conversation_id=conv,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint", status="PUBLISHED")
    )

    # Demoted leader message is completely ignored (never hits model)
    demoted_msg = msg.post(conv, "human:exleader", "Event is cancelled")
    gw = FakeGateway(
        knowledge=[
            KnowledgeDecision(
                conflicts=[
                    ConflictFinding(
                        topic="deadline",
                        core_activity_id=101,
                        core_field="registration_close",
                        core_value="Friday 23:59",
                        leader_quote="Deadline is Thursday",
                        description="Leader said Thursday but activity page says Friday",
                    )
                ]
            )
        ]
    )
    deps = _deps(settings, session_factory, core, msg, gw)
    await run_leader_statement(
        Lease(1, uuid4(), group.id, "leader_statement", [demoted_msg], False, 1),
        deps,
        now=T0,
    )
    assert gw.received_leader_statements == []

    # Real leader conflicts with Core -> conflict escalation created, zero knowledge pollution
    conf_msg = msg.post(conv, "human:chandra", "Deadline is Thursday")
    await run_leader_statement(
        Lease(2, uuid4(), group.id, "leader_statement", [conf_msg], False, 1),
        deps,
        now=T0 + timedelta(seconds=5),
    )

    async with session_factory() as session:
        assert await active_items(session, group.id) == []
        conflicts = await open_escalations(session, group.id, kind="conflict")
    assert len(conflicts) == 1
    assert conflicts[0].conflict_details is not None
    assert conflicts[0].conflict_details["core_field"] == "registration_close"
    assert len(core.notifications) == 1
    assert core.notifications[0]["kind"] == "conflict"
