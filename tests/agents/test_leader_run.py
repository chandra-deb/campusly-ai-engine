"""Tests for run_leader_statement (knowledge extraction, conflicts, silent closure)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents import copy as assistant_copy
from campusly_ai.agents.decisions import (
    AnswerDecision,
    ConflictFinding,
    KnowledgeChange,
    KnowledgeDecision,
    Outcome,
    SourceRef,
)
from campusly_ai.agents.leader_run import run_leader_statement
from campusly_ai.agents.question_run import run_question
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


async def test_cross_group_conflict_blocks_both_groups_and_resolves_on_supersede(
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    core, msg = FakeCore(now=T0), FakeMessaging(now=T0)
    conv_a = uuid4()
    conv_b = uuid4()
    agent_sub = "org-cess-assistant"
    grp_a = Group(
        id="grp-code-sprint",
        org_id="org-cess",
        conversation_id=conv_a,
        agent_sub=agent_sub,
    )
    grp_b = Group(
        id="grp-cess-members",
        org_id="org-cess",
        conversation_id=conv_b,
        agent_sub=agent_sub,
    )
    async with session_factory() as session:
        async with session.begin():
            session.add_all([grp_a, grp_b])

    msg.add_group(conv_a, {"human:u1", "human:chandra", f"agent:{agent_sub}"})
    msg.add_group(conv_b, {"human:u2", "human:nadia", f"agent:{agent_sub}"})
    core.add_group(
        GroupContext(
            group_id=grp_a.id,
            org_id="org-cess",
            conversation_id=conv_a,
            leaders=[Leader(sub="chandra", name="Chandra")],
            activity_ids=[101],
        )
    )
    core.add_group(
        GroupContext(
            group_id=grp_b.id,
            org_id="org-cess",
            conversation_id=conv_b,
            leaders=[Leader(sub="nadia", name="Nadia")],
            activity_ids=[101],
        )
    )
    core.add_activity(
        PublicActivity(id=101, org_id="org-cess", title="Code Sprint 2026", status="PUBLISHED")
    )
    core.names.update({"u1": "Aisha", "u2": "Rohan", "chandra": "Chandra", "nadia": "Nadia"})

    # Group A already learned "Java is fine"
    m_a1 = msg.post(conv_a, "human:chandra", "Java is fine for Code Sprint")
    async with session_factory() as session:
        async with session.begin():
            item_a = await add_item(
                session,
                grp_a.id,
                org_id="org-cess",
                activity_id=101,
                topic="language",
                statement="Java is fine for Code Sprint",
                status="answer",
                source=m_a1,
                stated_at=m_a1.created_at,
            )

    # Leader in Group B says "Python only"; model attempts both a forbidden foreign supersede
    # (must be dropped!) AND a valid cross-group conflict referencing item_a.id.
    msg.advance_time(30)
    m_b1 = msg.post(conv_b, "human:nadia", "Python only for Code Sprint")
    gw = FakeGateway(
        knowledge=[
            KnowledgeDecision(
                changes=[
                    KnowledgeChange(
                        action="supersede",
                        topic="language",
                        statement="Hijack Group A item",
                        status="answer",
                        activity_id=101,
                        target_item_id=item_a.id,
                    )
                ],
                conflicts=[
                    ConflictFinding(
                        topic="language",
                        item_ids=[item_a.id],
                        leader_quote="Python only for Code Sprint",
                        description="Nadia said Python only, conflicting with Chandra's Java note",
                    )
                ],
            )
        ],
        answers=[
            # Student in Group A asks while conflict is open -> model cites item_a -> CONFIRMING!
            AnswerDecision(
                outcome=Outcome.ANSWER,
                topic="language",
                activity_id=101,
                reply_text="Java is fine.",
                sources=[SourceRef(kind="knowledge", ref=item_a.id)],
            )
        ],
    )
    deps = _deps(settings, session_factory, core, msg, gw)
    await run_leader_statement(
        Lease(1, uuid4(), grp_b.id, "leader_statement", [m_b1], False, 1),
        deps,
        now=msg.now,
    )

    # Group B received item_a in org_knowledge, could NOT supersede it, and opened a conflict
    assert [k.id for k in gw.received_leader_statements[0].org_knowledge] == [item_a.id]
    async with session_factory() as session:
        assert [k.id for k in await active_items(session, grp_a.id)] == [item_a.id]
        assert await active_items(session, grp_b.id) == []
        conflicts_b = await open_escalations(session, grp_b.id, kind="conflict")
    assert len(conflicts_b) == 1
    assert conflicts_b[0].knowledge_item_ids == [item_a.id]
    assert conflicts_b[0].activity_id == 101
    assert len(core.notifications) == 1
    assert core.notifications[0]["kind"] == "conflict"

    # Student asks in Group A while conflict in Group B is open -> Group A replies CONFIRMING
    q_a = msg.post(conv_a, "human:u1", "Can we submit in Java?")
    await run_question(
        Lease(2, uuid4(), grp_a.id, "question", [q_a], False, 1),
        deps,
        now=msg.now,
    )
    assert [c.id for c in gw.received_questions[0].open_conflicts] == [conflicts_b[0].id]
    reply_a = msg.messages(conv_a)[-1]
    assert reply_a.text == assistant_copy.CONFIRMING
    assert reply_a.metadata is not None and reply_a.metadata["outcome"] == "confirming"

    # Leader in Group A supersedes item_a -> Group B's cross-group conflict resolves automatically!
    msg.advance_time(60)
    m_a2 = msg.post(conv_a, "human:chandra", "Update: confirmed Python only for Code Sprint")
    gw._knowledge = [
        KnowledgeDecision(
            changes=[
                KnowledgeChange(
                    action="supersede",
                    topic="language",
                    statement="Python only for Code Sprint",
                    status="answer",
                    activity_id=101,
                    target_item_id=item_a.id,
                )
            ]
        )
    ]
    await run_leader_statement(
        Lease(3, uuid4(), grp_a.id, "leader_statement", [m_a2], False, 1),
        deps,
        now=msg.now,
    )

    async with session_factory() as session:
        assert await open_escalations(session, grp_b.id, kind="conflict") == []
        closed_conf = (
            await session.execute(select(Escalation).where(Escalation.id == conflicts_b[0].id))
        ).scalar_one()
        new_items_a = await active_items(session, grp_a.id)
    assert closed_conf.status == "closed" and closed_conf.closed_reason == "resolved"
    assert len(new_items_a) == 1
    assert new_items_a[0].statement == "Python only for Code Sprint"

    # Subsequent question in Group A answers normally using the resolved item
    q_a2 = msg.post(conv_a, "human:u1", "So what language should we use?")
    gw._answers = [
        AnswerDecision(
            outcome=Outcome.ANSWER,
            topic="language",
            activity_id=101,
            reply_text="Confirmed: Python only for Code Sprint.",
            sources=[SourceRef(kind="knowledge", ref=new_items_a[0].id)],
        )
    ]
    await run_question(
        Lease(4, uuid4(), grp_a.id, "question", [q_a2], False, 1),
        deps,
        now=msg.now,
    )
    reply_a2 = msg.messages(conv_a)[-1]
    assert reply_a2.text == "Confirmed: Python only for Code Sprint."
    assert reply_a2.metadata is not None and reply_a2.metadata["outcome"] == "answer"
