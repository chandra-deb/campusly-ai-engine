"""Tests for knowledge and escalation store (org sharing, isolation, redaction, conflicts)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.db.models import Group
from campusly_ai.knowledge.store import (
    KnowledgeError,
    active_items,
    active_org_activity_items,
    add_item,
    close_escalation,
    close_escalation_by_message_seq,
    conflicts_touching,
    open_escalation,
    open_escalations,
    open_org_conflicts_touching,
    remove_item,
    remove_items_by_source_message,
    resolve_pending,
    supersede,
)
from campusly_ai.messaging.models import ChatMessage

T0 = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)


def _msg(seq: int, sender: str = "human:chandra", text: str = "fact") -> ChatMessage:
    return ChatMessage(
        id=uuid4(),
        seq=seq,
        sender=sender,
        created_at=T0 + timedelta(seconds=seq),
        text=text,
    )


async def test_supersede_resolve_pending_and_foreign_group_rejected(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    other_group = Group(
        id="grp-other",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add(other_group)
            m1 = _msg(1, text="Certificates depend on teacher")
            pending = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="certificate",
                statement="Waiting on teacher",
                status="pending",
                source=m1,
                stated_at=m1.created_at,
            )
            m2 = _msg(2, text="Certificates ready Friday")
            resolved = await resolve_pending(
                session,
                sample_group.id,
                pending.id,
                statement="Ready Friday at B201",
                source=m2,
                stated_at=m2.created_at,
            )
            active = await active_items(session, sample_group.id)
            assert [i.id for i in active] == [resolved.id]
            assert resolved.status == "answer"

            # Resolving a non-pending item raises KnowledgeError
            with pytest.raises(KnowledgeError):
                await resolve_pending(
                    session,
                    sample_group.id,
                    resolved.id,
                    statement="Again",
                    source=_msg(3),
                    stated_at=T0,
                )

            # Foreign group supersede rejected
            with pytest.raises(KnowledgeError):
                await supersede(
                    session,
                    other_group.id,
                    resolved.id,
                    org_id="org-cess",
                    topic="certificate",
                    statement="Hijack",
                    status="answer",
                    activity_id=101,
                    source=_msg(4),
                    stated_at=T0,
                )

            # Same-group supersede hides old
            m5 = _msg(5, text="Moved to B202")
            newer = await supersede(
                session,
                sample_group.id,
                resolved.id,
                org_id="org-cess",
                topic="certificate",
                statement="Ready Friday at B202",
                status="answer",
                activity_id=101,
                source=m5,
                stated_at=m5.created_at,
            )
            active2 = await active_items(session, sample_group.id)
            assert [i.id for i in active2] == [newer.id]


async def test_org_activity_items_shares_within_org_only(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    sibling = Group(
        id="grp-cess-members",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    foreign = Group(
        id="grp-debate",
        org_id="org-debate",
        conversation_id=uuid4(),
        agent_sub="org-debate-assistant",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add_all([sibling, foreign])
            m1 = _msg(1, text="Java is fine")
            item_cess = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="java",
                statement="Java is fine",
                status="answer",
                source=m1,
                stated_at=m1.created_at,
            )
            m2 = _msg(2, text="Debate secret")
            await add_item(
                session,
                foreign.id,
                org_id="org-debate",
                activity_id=101,
                topic="secret",
                statement="Debate secret",
                status="answer",
                source=m2,
                stated_at=m2.created_at,
            )

            shared = await active_org_activity_items(
                session, "org-cess", [101], exclude_group_id=sibling.id
            )
            assert [i.id for i in shared] == [item_cess.id]

            # Foreign org sees zero items from org-cess
            isolated = await active_org_activity_items(
                session, "org-debate", [101], exclude_group_id=foreign.id
            )
            assert isolated == []


async def test_remove_item_and_remove_by_source_message(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            m1 = _msg(1)
            m2 = _msg(2)
            i1 = await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="t1",
                statement="s1",
                status="answer",
                source=m1,
                stated_at=m1.created_at,
            )
            await add_item(
                session,
                sample_group.id,
                org_id="org-cess",
                activity_id=101,
                topic="t2",
                statement="s2",
                status="answer",
                source=m2,
                stated_at=m2.created_at,
            )
            assert await remove_item(session, sample_group.id, i1.id, now=T0) is True
            assert await remove_item(session, sample_group.id, i1.id, now=T0) is False
            retracted = await remove_items_by_source_message(
                session, sample_group.id, m2.id, now=T0
            )
            assert retracted == 1
            assert await active_items(session, sample_group.id) == []


async def test_escalations_unique_conflicts_and_close_once(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    async with session_factory() as session:
        async with session.begin():
            q_msg = _msg(10, sender="human:u1", text="Can we use Java?")
            esc1, c1 = await open_escalation(
                session,
                sample_group.id,
                kind="question",
                message=q_msg,
                topic="java",
                activity_id=101,
                asker_sub="u1",
            )
            esc2, c2 = await open_escalation(
                session,
                sample_group.id,
                kind="question",
                message=q_msg,
                topic="java",
                activity_id=101,
                asker_sub="u1",
            )
            assert c1 is True and c2 is False and esc1.id == esc2.id

            conf_msg = _msg(11, sender="human:chandra", text="Deadline Thursday")
            conf, cc = await open_escalation(
                session,
                sample_group.id,
                kind="conflict",
                message=conf_msg,
                topic="deadline",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[5, 6],
                conflict_details={"core_field": "registration_close", "core_value": "Friday"},
            )
            assert cc is True
            assert conf.conflict_details == {
                "core_field": "registration_close",
                "core_value": "Friday",
            }
            assert [c.id for c in await conflicts_touching(session, sample_group.id, [6])] == [
                conf.id
            ]

            assert (
                await close_escalation_by_message_seq(
                    session, sample_group.id, q_msg.seq, reason="leader_replied", now=T0
                )
                is True
            )
            assert (
                await close_escalation(session, sample_group.id, esc1.id, reason="answered", now=T0)
                is False
            )
            remaining = await open_escalations(session, sample_group.id)
            assert [e.id for e in remaining] == [conf.id]


async def test_open_org_conflicts_touching_scoped_to_org_and_open_only(
    session_factory: async_sessionmaker[AsyncSession],
    sample_group: Group,
) -> None:
    sibling = Group(
        id="grp-cess-members",
        org_id="org-cess",
        conversation_id=uuid4(),
        agent_sub="org-cess-assistant",
    )
    other_org = Group(
        id="grp-debate",
        org_id="org-debate",
        conversation_id=uuid4(),
        agent_sub="org-debate-assistant",
    )
    async with session_factory() as session:
        async with session.begin():
            session.add_all([sibling, other_org])
            conf_sibling, _ = await open_escalation(
                session,
                sibling.id,
                kind="conflict",
                message=_msg(1, text="Python only"),
                topic="language",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[10, 11],
            )
            conf_closed, _ = await open_escalation(
                session,
                sibling.id,
                kind="conflict",
                message=_msg(2, text="Closed conflict"),
                topic="old",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[10],
            )
            await close_escalation(session, sibling.id, conf_closed.id, reason="resolved", now=T0)
            await open_escalation(
                session,
                other_org.id,
                kind="conflict",
                message=_msg(3, text="Foreign org conflict"),
                topic="language",
                activity_id=101,
                asker_sub=None,
                knowledge_item_ids=[10],
            )

            found_all = await open_org_conflicts_touching(session, "org-cess", [10])
            assert [c.id for c in found_all] == [conf_sibling.id]

            found_excluded = await open_org_conflicts_touching(
                session, "org-cess", [10], exclude_group_id=sibling.id
            )
            assert found_excluded == []

            found_other_org = await open_org_conflicts_touching(session, "org-debate", [10])
            assert len(found_other_org) == 1
            assert found_other_org[0].group_id == other_org.id
