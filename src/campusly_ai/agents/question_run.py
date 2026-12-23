"""Question run handler: assemble trusted context, validate decision, post reply & escalate."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from sqlalchemy import select

from campusly_ai.agents.context import (
    ActivityLookupResult,
    EscalationView,
    KnowledgeView,
    QuestionContext,
)
from campusly_ai.agents.copy import UNKNOWN_NAME
from campusly_ai.agents.decisions import Outcome
from campusly_ai.agents.validation import build_message_metadata, validate_answer
from campusly_ai.core.models import PublicActivity
from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import GroupResyncInProgressError, Lease
from campusly_ai.knowledge.store import (
    active_items,
    active_org_activity_items,
    open_escalation,
    open_escalations,
    open_org_conflicts_touching,
)
from campusly_ai.messaging.client import MessagingConflict

logger = logging.getLogger(__name__)


def _to_knowledge_view(
    item: KnowledgeItem,
    names: dict[str, str],
    *,
    group_name: str | None = None,
) -> KnowledgeView:
    return KnowledgeView(
        id=item.id,
        group_id=item.group_id,
        group_name=group_name,
        activity_id=item.activity_id,
        topic=item.topic,
        statement=item.statement,
        status=item.status,
        source_message_id=item.source_message_id,
        author_name=names.get(item.author_sub, UNKNOWN_NAME),
        stated_at=item.stated_at,
    )


def _to_escalation_view(esc: Escalation) -> EscalationView:
    return EscalationView(
        id=esc.id,
        kind=esc.kind,
        topic=esc.topic,
        message_id=esc.message_id,
        message_seq=esc.message_seq,
        activity_id=esc.activity_id,
        knowledge_item_ids=list(esc.knowledge_item_ids),
        conflict_details=esc.conflict_details,
    )


async def _load_active_group(deps: Deps, group_id: str, *, now: datetime) -> Group | None:
    async with deps.session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == group_id))
        ).scalar_one_or_none()
    if group is None:
        return None
    if group.mode == "off":
        return None
    if group.needs_resync:
        raise GroupResyncInProgressError(group.id)
    if group.paused_until is not None and group.paused_until > now:
        return None
    return group


async def run_question(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Execute one claimed student question run without holding DB transactions across I/O."""
    if not lease.messages or lease.group_id is None:
        return

    group = await _load_active_group(deps, lease.group_id, now=now)
    if group is None:
        return

    first_msg = lease.messages[0]
    last_msg = lease.messages[-1]

    # Load authoritative Core group context first (no DB tx open)
    group_ctx = await deps.core.group_context(group.id)
    if group_ctx is None:
        return
    leader_subs = {leader.sub for leader in group_ctx.leaders}

    # Load local knowledge + open escalations (including same-org conflicts touching visible items)
    async with deps.session_factory() as session:
        local_items = await active_items(session, group.id)
        org_items = await active_org_activity_items(
            session,
            group.org_id,
            group_ctx.activity_ids,
            exclude_group_id=group.id,
        )
        open_escs = await open_escalations(session, group.id)
        org_conflicts = await open_org_conflicts_touching(
            session,
            group.org_id,
            [k.id for k in [*local_items, *org_items]],
            exclude_group_id=group.id,
        )

    # Fetch covered published activities in parallel
    activity_results = (
        await asyncio.gather(*(deps.core.public_activity(aid) for aid in group_ctx.activity_ids))
        if group_ctx.activity_ids
        else []
    )
    covered: list[PublicActivity] = []
    unpublished_ids: list[int] = []
    for aid, act in zip(group_ctx.activity_ids, activity_results, strict=True):
        if act is None:
            unpublished_ids.append(aid)
        else:
            covered.append(act)

    # Ambiguous question? Run lightweight detector before fetching history/answering.
    if lease.maybe:
        joined = "\n".join(m.text for m in lease.messages if m.text)
        titles = [a.title for a in covered]
        topics = sorted({item.topic for item in local_items})
        is_q = await deps.gateway.is_activity_question(joined, titles=titles, topics=topics)
        if not is_q:
            return

    # Check Messaging history for recent context and verify no leader already replied to first_msg
    msg_client = deps.messaging_for_agent(group.agent_sub)
    after_check, recent_page = await asyncio.gather(
        msg_client.history(group.conversation_id, after=first_msg.seq, limit=100),
        msg_client.history(group.conversation_id, limit=deps.settings.recent_messages),
    )

    for later in after_check.messages:
        if (
            not later.is_redacted
            and later.kind == "human"
            and later.sub in leader_subs
            and later.reply_to_seq == first_msg.seq
        ):
            return

    recent = [
        m for m in recent_page.messages if m.seq > group.agent_joined_seq and not m.is_redacted
    ]

    # Resolve Campusly user names for asker + knowledge authors
    subs_needed = [first_msg.sub] + [k.author_sub for k in [*local_items, *org_items]]
    names = await deps.core.user_names(subs_needed)
    for leader in group_ctx.leaders:
        names.setdefault(leader.sub, leader.name)

    knowledge_views = [_to_knowledge_view(item, names) for item in local_items]
    org_knowledge_views = [_to_knowledge_view(item, names) for item in org_items]
    open_questions = [_to_escalation_view(e) for e in open_escs if e.kind == "question"]
    open_conflicts = [_to_escalation_view(e) for e in open_escs if e.kind == "conflict"]
    seen_conflict_ids = {c.id for c in open_conflicts}
    for org_conf in org_conflicts:
        if org_conf.id not in seen_conflict_ids:
            open_conflicts.append(_to_escalation_view(org_conf))
            seen_conflict_ids.add(org_conf.id)

    ctx = QuestionContext(
        org_id=group.org_id,
        group_id=group.id,
        asker_sub=first_msg.sub,
        asker_name=names.get(first_msg.sub, "a student"),
        question=lease.messages,
        recent=recent,
        covered=covered,
        unpublished_ids=unpublished_ids,
        knowledge=knowledge_views,
        org_knowledge=org_knowledge_views,
        open_questions=open_questions,
        open_conflicts=open_conflicts,
    )

    looked_up: dict[int, PublicActivity] = {}
    extra_org_knowledge: list[KnowledgeView] = []
    extra_open_conflicts: list[EscalationView] = []
    known_org_knowledge_ids = {v.id for v in org_knowledge_views}
    org_items_by_activity: dict[int, list[KnowledgeView]] = {}
    for view in org_knowledge_views:
        if view.activity_id is not None:
            org_items_by_activity.setdefault(view.activity_id, []).append(view)
    conflicts_by_item_id: dict[int, list[EscalationView]] = {}
    for conf in open_conflicts:
        for kid in conf.knowledge_item_ids:
            conflicts_by_item_id.setdefault(kid, []).append(conf)

    async def lookup(name: str) -> list[ActivityLookupResult]:
        refs = await deps.core.search_activities(name, limit=5)
        if not refs:
            return []
        fetched = await asyncio.gather(*(deps.core.public_activity(r.id) for r in refs))
        found: list[PublicActivity] = []
        same_org_ids: list[int] = []
        for act in fetched:
            if act is not None:
                looked_up[act.id] = act
                found.append(act)
                if act.org_id == group.org_id:
                    same_org_ids.append(act.id)
        if same_org_ids:
            async with deps.session_factory() as session:
                more_items = await active_org_activity_items(
                    session,
                    group.org_id,
                    same_org_ids,
                    exclude_group_id=group.id,
                )
                more_conflicts = await open_org_conflicts_touching(
                    session,
                    group.org_id,
                    [k.id for k in more_items],
                )
            new_items = [item for item in more_items if item.id not in known_org_knowledge_ids]
            if new_items:
                extra_names = await deps.core.user_names([k.author_sub for k in new_items])
                merged_names = {**names, **extra_names}
                for item in new_items:
                    view = _to_knowledge_view(item, merged_names)
                    known_org_knowledge_ids.add(item.id)
                    extra_org_knowledge.append(view)
                    if view.activity_id is not None:
                        org_items_by_activity.setdefault(view.activity_id, []).append(view)
            for org_conf in more_conflicts:
                if org_conf.id not in seen_conflict_ids:
                    conf_view = _to_escalation_view(org_conf)
                    seen_conflict_ids.add(conf_view.id)
                    extra_open_conflicts.append(conf_view)
                    for kid in conf_view.knowledge_item_ids:
                        conflicts_by_item_id.setdefault(kid, []).append(conf_view)

        results: list[ActivityLookupResult] = []
        for act in found:
            if act.org_id != group.org_id:
                results.append(ActivityLookupResult(activity=act))
                continue
            act_knowledge = list(org_items_by_activity.get(act.id, ()))
            act_conflicts: list[EscalationView] = []
            seen_act_conflicts: set[int] = set()
            for item_view in act_knowledge:
                for conf_view in conflicts_by_item_id.get(item_view.id, ()):
                    if conf_view.id not in seen_act_conflicts:
                        act_conflicts.append(conf_view)
                        seen_act_conflicts.add(conf_view.id)
            results.append(
                ActivityLookupResult(
                    activity=act,
                    same_org_knowledge=act_knowledge,
                    open_conflicts=act_conflicts,
                )
            )
        return results

    raw_decision = await deps.gateway.answer(ctx, lookup=lookup)

    # Include any same-org activity knowledge & conflicts loaded via lookup_activity tool
    effective_ctx = QuestionContext(
        org_id=ctx.org_id,
        group_id=ctx.group_id,
        asker_sub=ctx.asker_sub,
        asker_name=ctx.asker_name,
        question=ctx.question,
        recent=ctx.recent,
        covered=ctx.covered,
        unpublished_ids=ctx.unpublished_ids,
        knowledge=ctx.knowledge,
        org_knowledge=[*ctx.org_knowledge, *extra_org_knowledge],
        open_questions=ctx.open_questions,
        open_conflicts=[*ctx.open_conflicts, *extra_open_conflicts],
    )
    decision = validate_answer(raw_decision, effective_ctx, looked_up=looked_up)

    if decision.outcome == Outcome.SILENT:
        return

    # Re-check group was not deleted, paused, or turned off while model ran
    still_active = await _load_active_group(deps, lease.group_id, now=now)
    if still_active is None:
        return

    metadata = build_message_metadata(decision, effective_ctx, looked_up=looked_up)
    reply_text = (decision.reply_text or "").strip()
    if not reply_text:
        return

    try:
        await msg_client.send(
            group.conversation_id,
            client_key=f"q-{first_msg.id}",
            text=reply_text,
            reply_to_seq=last_msg.seq,
            metadata=metadata,
        )
    except MessagingConflict:
        # Idempotent retry hit key_conflict after an earlier delivery; do not post twice.
        logger.info("question_reply_already_sent group_id=%s", group.id)

    if decision.outcome == Outcome.PASSED_ON:
        async with deps.session_factory() as session:
            async with session.begin():
                esc, created = await open_escalation(
                    session,
                    group.id,
                    kind="question",
                    message=first_msg,
                    topic=decision.topic or "general",
                    activity_id=decision.activity_id,
                    asker_sub=first_msg.sub,
                )
        if created:
            await deps.core.notify_leaders(
                group.id,
                kind="escalation",
                message_id=first_msg.id,
                summary=esc.topic,
                idempotency_key=f"esc-{esc.id}",
            )
