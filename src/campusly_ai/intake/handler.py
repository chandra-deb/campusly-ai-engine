"""Shared intake message handler used by both F8 durable consumer and cursor poller."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import delete, func, select, update

from campusly_ai.db.models import Group, PersonalDm, Proposal, ProposalRevision, Run
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import (
    cancel_pending_message,
    cancel_pending_personal_dm_message,
    cancel_pending_personal_dm_runs,
    enqueue_leader_statement,
    enqueue_personal_dm_turn,
    enqueue_question,
)
from campusly_ai.intake.triggers import Trigger, classify
from campusly_ai.knowledge.store import remove_items_by_source_message
from campusly_ai.messaging.models import ChatMessage

logger = logging.getLogger(__name__)

_COMPLETE_DM_PREFIXES: tuple[str, ...] = (
    "use ",
    "show ",
    "list ",
    "create ",
    "make ",
    "clone ",
    "edit ",
    "update ",
    "change ",
    "add ",
    "remove ",
    "delete ",
    "publish ",
    "extend ",
    "activate ",
    "deactivate ",
    "assign ",
    "cancel",
    "scrap",
    "yes",
    "no",
)


async def _fetch_group_context_and_titles(
    group_id: str,
    deps: Deps,
) -> tuple[frozenset[str], list[str], bool] | None:
    """Fetch authoritative leader subs and covered published titles outside any DB tx."""
    ctx = await deps.core.group_context(group_id)
    if ctx is None:
        return None
    leader_subs = frozenset(leader.sub for leader in ctx.leaders)
    if not ctx.activity_ids:
        return leader_subs, [], False

    activities = await asyncio.gather(*(deps.core.public_activity(aid) for aid in ctx.activity_ids))
    titles = [a.title for a in activities if a is not None]
    return leader_subs, titles, len(ctx.activity_ids) == 1


def _normalize_mode(raw: str) -> Literal["auto", "mention_only", "off"]:
    if raw == "mention_only":
        return "mention_only"
    if raw == "off":
        return "off"
    return "auto"


def _is_complete_dm_message(text: str) -> bool:
    """Distinguish complete organizer prompts/chips from short multi-bubble fragments."""
    cleaned = text.strip()
    if not cleaned:
        return False
    if cleaned[-1] in ".?!":
        return True
    words = cleaned.split()
    if len(words) >= 6:
        return True
    lower = cleaned.lower()
    if any(lower.startswith(prefix) for prefix in _COMPLETE_DM_PREFIXES):
        return True
    return False


async def ingest_messages(
    group_id: str,
    messages: Sequence[ChatMessage],
    deps: Deps,
    *,
    now: datetime,
    advance_cursor: bool = True,
    skip_already_seen: bool = False,
    max_question_age_seconds: int | None = None,
) -> int:
    """Classify and enqueue a batch of messages for `group_id` in one short DB transaction."""
    if not messages:
        return 0

    meta = await _fetch_group_context_and_titles(group_id, deps)
    if meta is None:
        return 0
    leader_subs, titles, has_single_activity = meta

    ordered = sorted(messages, key=lambda m: m.seq)
    processed = 0
    one_hour_ago = now - timedelta(hours=1)

    async with deps.session_factory() as session:
        async with session.begin():
            group = (
                await session.execute(select(Group).where(Group.id == group_id).with_for_update())
            ).scalar_one_or_none()
            if group is None:
                return 0

            agent_sender = f"agent:{group.agent_sub}"
            recent_question_count = int(
                (
                    await session.execute(
                        select(func.count(Run.id)).where(
                            Run.group_id == group_id,
                            Run.kind == "question",
                            Run.created_at >= one_hour_ago,
                        )
                    )
                ).scalar_one()
            )

            mode = _normalize_mode(group.mode)
            for msg in ordered:
                if msg.seq <= group.agent_joined_seq:
                    continue
                if msg.is_redacted:
                    await cancel_pending_message(session, group_id, msg.id, now=now)
                    await remove_items_by_source_message(session, group_id, msg.id, now=now)
                    processed += 1
                    continue
                if skip_already_seen and msg.seq <= group.cursor_seq:
                    continue

                classification = classify(
                    msg,
                    agent_sender=agent_sender,
                    leader_subs=leader_subs,
                    activity_titles=titles,
                    mode=mode,
                    has_single_activity=has_single_activity,
                )

                if Trigger.PAUSE in classification.triggers:
                    minutes = classification.pause_minutes or 60
                    group.paused_until = now + timedelta(minutes=minutes)
                if Trigger.RESUME in classification.triggers:
                    group.paused_until = None

                is_paused = group.paused_until is not None and group.paused_until > now

                if Trigger.LEADER_STATEMENT in classification.triggers and mode != "off":
                    await enqueue_leader_statement(session, group_id, msg, now=now)

                if not is_paused and mode != "off":
                    is_q = Trigger.QUESTION in classification.triggers
                    is_maybe = Trigger.MAYBE_QUESTION in classification.triggers
                    is_stale_question = (
                        max_question_age_seconds is not None
                        and (now - msg.created_at).total_seconds() > max_question_age_seconds
                    )
                    if (is_q or is_maybe) and not is_stale_question:
                        if recent_question_count >= deps.settings.question_runs_per_hour:
                            logger.warning("group_rate_limited group_id=%s", group_id)
                        else:
                            window = (
                                deps.settings.coalesce_complete_seconds
                                if classification.complete
                                else deps.settings.coalesce_seconds
                            )
                            enqueued_id = await enqueue_question(
                                session,
                                group_id,
                                msg,
                                maybe=is_maybe and not is_q,
                                now=now,
                                coalesce_seconds=window,
                            )
                            if enqueued_id is not None:
                                recent_question_count += 1
                processed += 1

            if advance_cursor and ordered[-1].seq > group.cursor_seq:
                group.cursor_seq = ordered[-1].seq

    return processed


async def ingest_personal_dm_messages(
    user_id: str,
    messages: Sequence[ChatMessage],
    deps: Deps,
    *,
    now: datetime,
    advance_cursor: bool = True,
    skip_already_seen: bool = False,
    max_age_seconds: int | None = None,
) -> int:
    """Enqueue/coalesce Personal Assistant DM messages from `human:<user_id>` in one short TX."""
    if not messages:
        return 0

    ordered = sorted(messages, key=lambda m: m.seq)
    processed = 0
    one_hour_ago = now - timedelta(hours=1)
    expected_human_sender = f"human:{user_id}"

    async with deps.session_factory() as session:
        async with session.begin():
            dm = (
                await session.execute(
                    select(PersonalDm).where(PersonalDm.user_id == user_id).with_for_update()
                )
            ).scalar_one_or_none()
            if dm is None:
                return 0

            recent_turn_count = int(
                (
                    await session.execute(
                        select(func.count(Run.id)).where(
                            Run.personal_dm_user_id == user_id,
                            Run.kind == "personal_dm_turn",
                            Run.created_at >= one_hour_ago,
                        )
                    )
                ).scalar_one()
            )

            for msg in ordered:
                if msg.seq <= dm.agent_joined_seq:
                    continue
                if msg.is_redacted:
                    await cancel_pending_personal_dm_message(session, user_id, msg.id, now=now)
                    processed += 1
                    continue
                if skip_already_seen and msg.seq <= dm.cursor_seq:
                    continue

                if msg.sender == expected_human_sender and msg.text:
                    is_stale = (
                        max_age_seconds is not None
                        and (now - msg.created_at).total_seconds() > max_age_seconds
                    )
                    if not is_stale:
                        if recent_turn_count >= deps.settings.personal_dm_runs_per_hour:
                            logger.warning("personal_dm_rate_limited")
                        else:
                            window = (
                                deps.settings.dm_coalesce_complete_seconds
                                if _is_complete_dm_message(msg.text)
                                else deps.settings.dm_coalesce_seconds
                            )
                            enqueued_id = await enqueue_personal_dm_turn(
                                session,
                                user_id,
                                msg,
                                now=now,
                                coalesce_seconds=window,
                            )
                            if enqueued_id is not None:
                                recent_turn_count += 1
                processed += 1

            if advance_cursor and ordered[-1].seq > dm.cursor_seq:
                dm.cursor_seq = ordered[-1].seq
                dm.updated_at = now

    return processed


async def handle_redaction(
    group_id: str,
    message_id: UUID,
    deps: Deps,
    *,
    now: datetime,
) -> None:
    """Cancel pending runs and retract active knowledge derived from a recalled message."""
    async with deps.session_factory() as session:
        async with session.begin():
            await cancel_pending_message(session, group_id, message_id, now=now)
            await remove_items_by_source_message(session, group_id, message_id, now=now)


async def handle_personal_dm_redaction(
    user_id: str,
    message_id: UUID,
    deps: Deps,
    *,
    now: datetime,
) -> None:
    """Cancel a recalled human message from any pending Personal DM run."""
    async with deps.session_factory() as session:
        async with session.begin():
            await cancel_pending_personal_dm_message(session, user_id, message_id, now=now)


async def handle_group_removed(group_id: str, deps: Deps) -> None:
    """Remove a group locally after conversation.deleted.v1 or agent member.removed.v1."""
    async with deps.session_factory() as session:
        async with session.begin():
            await session.execute(delete(Group).where(Group.id == group_id))


async def handle_personal_dm_removed(user_id: str, deps: Deps, *, now: datetime) -> None:
    """Remove a Personal DM registration and cancel pending DM runs and open proposals."""
    async with deps.session_factory() as session:
        async with session.begin():
            open_proposals = list(
                (
                    await session.execute(
                        select(Proposal)
                        .where(
                            Proposal.owner_user_id == user_id,
                            Proposal.status == "pending_approval",
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            for prop in open_proposals:
                prop.status = "cancelled"
                prop.decision = "cancel"
                prop.decided_variant = None
                prop.decided_at = now
                prop.updated_at = now
                await session.execute(
                    update(ProposalRevision)
                    .where(
                        ProposalRevision.proposal_id == prop.id,
                        ProposalRevision.revision == prop.current_revision,
                        ProposalRevision.status == "pending_approval",
                    )
                    .values(status="cancelled")
                )
            await cancel_pending_personal_dm_runs(session, user_id, now=now)
            await session.execute(delete(PersonalDm).where(PersonalDm.user_id == user_id))
