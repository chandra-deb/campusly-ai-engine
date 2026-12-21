"""Leader-statement run: extract knowledge, close escalations silently, record conflicts."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from sqlalchemy import select

from campusly_ai.agents.context import (
    EscalationView,
    KnowledgeView,
    LeaderStatementContext,
)
from campusly_ai.agents.copy import UNKNOWN_NAME
from campusly_ai.agents.decisions import (
    ConflictFinding,
    KnowledgeChange,
    KnowledgeDecision,
)
from campusly_ai.core.models import PublicActivity
from campusly_ai.db.models import Group
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import Lease
from campusly_ai.knowledge.store import (
    active_items,
    add_item,
    close_escalation,
    close_escalation_by_message_seq,
    conflicts_touching,
    open_escalation,
    open_escalations,
    resolve_pending,
    supersede,
)


def validate_knowledge(
    decision: KnowledgeDecision,
    ctx: LeaderStatementContext,
) -> KnowledgeDecision:
    """Drop invalid, foreign-item, or uncovered-activity mutations from model output."""
    covered_ids = {a.id for a in ctx.covered}
    active_by_id = {k.id: k for k in ctx.knowledge}
    open_q_ids = {q.id for q in ctx.open_questions}

    valid_changes: list[KnowledgeChange] = []
    for change in decision.changes:
        if change.activity_id is not None and change.activity_id not in covered_ids:
            continue
        if change.action == "add":
            valid_changes.append(change)
        elif change.action == "supersede":
            if change.target_item_id is None or change.target_item_id not in active_by_id:
                continue
            valid_changes.append(change)
        elif change.action == "resolve_pending":
            if change.target_item_id is None:
                continue
            target = active_by_id.get(change.target_item_id)
            if target is None or target.status != "pending":
                continue
            valid_changes.append(
                KnowledgeChange(
                    action="resolve_pending",
                    topic=change.topic,
                    statement=change.statement,
                    status="answer",
                    activity_id=change.activity_id,
                    target_item_id=change.target_item_id,
                )
            )

    valid_answered = [eid for eid in decision.answers_escalation_ids if eid in open_q_ids]

    valid_conflicts: list[ConflictFinding] = []
    for finding in decision.conflicts:
        if any(item_id not in active_by_id for item_id in finding.item_ids):
            continue
        if finding.core_activity_id is not None and finding.core_activity_id not in covered_ids:
            continue
        if not finding.item_ids and finding.core_activity_id is None:
            continue
        valid_conflicts.append(finding)

    return KnowledgeDecision(
        changes=valid_changes,
        answers_escalation_ids=valid_answered,
        conflicts=valid_conflicts,
    )


async def run_leader_statement(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Process one verified leader message; never posts closed-loop bot replies."""
    if not lease.messages:
        return
    msg = lease.messages[0]
    if msg.is_redacted or msg.text is None:
        return

    async with deps.session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == lease.group_id))
        ).scalar_one_or_none()
    if group is None or group.mode == "off":
        return

    group_ctx = await deps.core.group_context(group.id)
    if group_ctx is None:
        return

    leader_map = {leader.sub: leader.name for leader in group_ctx.leaders}
    if msg.kind != "human" or msg.sub not in leader_map:
        # Demoted leader or non-leader -> ignore completely.
        return

    author_name = leader_map[msg.sub]

    # Direct reply to an open question escalation closes it immediately and silently.
    if msg.reply_to_seq is not None:
        async with deps.session_factory() as session:
            async with session.begin():
                await close_escalation_by_message_seq(
                    session,
                    group.id,
                    msg.reply_to_seq,
                    reason="leader_replied",
                    now=now,
                )

    # Assemble LeaderStatementContext outside DB tx
    async with deps.session_factory() as session:
        local_items = await active_items(session, group.id)
        open_escs = await open_escalations(session, group.id)

    activity_results = (
        await asyncio.gather(*(deps.core.public_activity(aid) for aid in group_ctx.activity_ids))
        if group_ctx.activity_ids
        else []
    )
    covered: list[PublicActivity] = [a for a in activity_results if a is not None]

    msg_client = deps.messaging_for_agent(group.agent_sub)
    recent_page = await msg_client.history(
        group.conversation_id, limit=deps.settings.recent_messages
    )
    recent = [
        m for m in recent_page.messages if m.seq > group.agent_joined_seq and not m.is_redacted
    ]

    names = await deps.core.user_names([k.author_sub for k in local_items])
    names.update(leader_map)

    knowledge_views = [
        KnowledgeView(
            id=item.id,
            group_id=item.group_id,
            group_name=None,
            activity_id=item.activity_id,
            topic=item.topic,
            statement=item.statement,
            status=item.status,
            source_message_id=item.source_message_id,
            author_name=names.get(item.author_sub, UNKNOWN_NAME),
            stated_at=item.stated_at,
        )
        for item in local_items
    ]
    open_questions = [
        EscalationView(
            id=e.id,
            kind=e.kind,
            topic=e.topic,
            message_id=e.message_id,
            message_seq=e.message_seq,
            activity_id=e.activity_id,
            knowledge_item_ids=list(e.knowledge_item_ids),
            conflict_details=e.conflict_details,
        )
        for e in open_escs
        if e.kind == "question"
    ]
    open_conflicts = [
        EscalationView(
            id=e.id,
            kind=e.kind,
            topic=e.topic,
            message_id=e.message_id,
            message_seq=e.message_seq,
            activity_id=e.activity_id,
            knowledge_item_ids=list(e.knowledge_item_ids),
            conflict_details=e.conflict_details,
        )
        for e in open_escs
        if e.kind == "conflict"
    ]

    ctx = LeaderStatementContext(
        org_id=group.org_id,
        group_id=group.id,
        message=msg,
        author_name=author_name,
        covered=covered,
        knowledge=knowledge_views,
        open_questions=open_questions,
        open_conflicts=open_conflicts,
        recent=recent,
    )

    decision = validate_knowledge(await deps.gateway.extract_knowledge(ctx), ctx)

    newly_created_conflicts: list[tuple[int, str]] = []
    stated_at = msg.created_at

    async with deps.session_factory() as session:
        async with session.begin():
            superseded_ids: list[int] = []
            for change in decision.changes:
                if change.action == "add":
                    await add_item(
                        session,
                        group.id,
                        org_id=group.org_id,
                        activity_id=change.activity_id,
                        topic=change.topic,
                        statement=change.statement,
                        status=change.status,
                        source=msg,
                        stated_at=stated_at,
                    )
                elif change.action == "supersede" and change.target_item_id is not None:
                    await supersede(
                        session,
                        group.id,
                        change.target_item_id,
                        org_id=group.org_id,
                        topic=change.topic,
                        statement=change.statement,
                        status=change.status,
                        activity_id=change.activity_id,
                        source=msg,
                        stated_at=stated_at,
                    )
                    superseded_ids.append(change.target_item_id)
                elif change.action == "resolve_pending" and change.target_item_id is not None:
                    await resolve_pending(
                        session,
                        group.id,
                        change.target_item_id,
                        statement=change.statement,
                        source=msg,
                        stated_at=stated_at,
                    )
                    superseded_ids.append(change.target_item_id)

            if superseded_ids:
                touched = await conflicts_touching(session, group.id, superseded_ids)
                for conflict in touched:
                    await close_escalation(
                        session, group.id, conflict.id, reason="resolved", now=now
                    )

            for finding in decision.conflicts:
                details: dict[str, Any] = {
                    "summary": finding.description,
                    "leader_quote": finding.leader_quote or msg.text,
                    "leader_message_id": str(msg.id),
                    "leader_name": author_name,
                    "core_field": finding.core_field,
                    "core_value": finding.core_value,
                }
                esc, created = await open_escalation(
                    session,
                    group.id,
                    kind="conflict",
                    message=msg,
                    topic=finding.topic,
                    activity_id=finding.core_activity_id,
                    asker_sub=None,
                    knowledge_item_ids=finding.item_ids,
                    conflict_details=details,
                )
                if created:
                    newly_created_conflicts.append((esc.id, finding.description))

            for answered_id in decision.answers_escalation_ids:
                await close_escalation(session, group.id, answered_id, reason="answered", now=now)

    # Notify leaders for newly opened conflicts (unless paused); never post closed-loop replies.
    is_paused = group.paused_until is not None and group.paused_until > now
    if not is_paused:
        for conflict_id, summary in newly_created_conflicts:
            await deps.core.notify_leaders(
                group.id,
                kind="conflict",
                message_id=msg.id,
                summary=summary,
                idempotency_key=f"conf-{conflict_id}",
            )
