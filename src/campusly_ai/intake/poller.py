"""Cursor-polling fallback intake transport and 410 cursor_expired history resync helpers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select

from campusly_ai.core.client import CorePermissionDenied, CoreUnavailable
from campusly_ai.db.models import Escalation, Group, KnowledgeItem, PersonalDm, Run
from campusly_ai.deps import Deps
from campusly_ai.intake.handler import (
    handle_group_removed,
    handle_personal_dm_redaction,
    handle_personal_dm_removed,
    handle_redaction,
    ingest_messages,
    ingest_personal_dm_messages,
)
from campusly_ai.messaging.client import MessagingRetryable, MessagingUnavailable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PollOutcome:
    """Result of polling or resyncing one group or Personal DM's Messaging history."""

    processed: int
    caught_up: bool
    removed: bool = False


async def _scan_missed_redactions(
    group: Group,
    deps: Deps,
    *,
    now: datetime,
    strict: bool,
) -> bool:
    """Scan tracked pre-outage messages (`<= cursor_seq`) for missed redactions after outage."""
    if group.cursor_seq <= 0:
        return True

    async with deps.session_factory() as session:
        min_k_seq = (
            await session.execute(
                select(func.min(KnowledgeItem.source_seq)).where(
                    KnowledgeItem.group_id == group.id,
                    KnowledgeItem.source_kind == "chat",
                    KnowledgeItem.superseded_by.is_(None),
                    KnowledgeItem.removed_at.is_(None),
                    KnowledgeItem.source_seq.is_not(None),
                )
            )
        ).scalar_one_or_none()
        min_e_seq = (
            await session.execute(
                select(func.min(Escalation.message_seq)).where(
                    Escalation.group_id == group.id,
                    Escalation.origin == "chat",
                    Escalation.status == "open",
                    Escalation.message_seq > 0,
                )
            )
        ).scalar_one_or_none()

        tracked_seqs = [
            s for s in (min_k_seq, min_e_seq) if s is not None and s <= group.cursor_seq
        ]
        has_pending_runs = (
            await session.execute(
                select(Run.id)
                .where(
                    Run.group_id == group.id,
                    Run.status == "pending",
                    Run.kind.in_(("question", "leader_statement")),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if not tracked_seqs and has_pending_runs is None:
            return True

        tracked_k_rows = list(
            (
                await session.execute(
                    select(KnowledgeItem.source_message_id, KnowledgeItem.source_seq).where(
                        KnowledgeItem.group_id == group.id,
                        KnowledgeItem.source_kind == "chat",
                        KnowledgeItem.superseded_by.is_(None),
                        KnowledgeItem.removed_at.is_(None),
                        KnowledgeItem.source_message_id.is_not(None),
                        KnowledgeItem.source_seq.is_not(None),
                    )
                )
            ).all()
        )
        tracked_e_rows = list(
            (
                await session.execute(
                    select(Escalation.message_id, Escalation.message_seq).where(
                        Escalation.group_id == group.id,
                        Escalation.origin == "chat",
                        Escalation.status == "open",
                        Escalation.message_seq > 0,
                    )
                )
            ).all()
        )
        pending_runs = list(
            (
                await session.execute(
                    select(Run.payload).where(
                        Run.group_id == group.id,
                        Run.status == "pending",
                        Run.kind.in_(("question", "leader_statement")),
                    )
                )
            )
            .scalars()
            .all()
        )

    tracked_by_seq: dict[int, set[UUID]] = {}
    for mid, seq in tracked_k_rows:
        if mid is not None and seq is not None and seq <= group.cursor_seq:
            tracked_by_seq.setdefault(int(seq), set()).add(mid)
    for mid, seq in tracked_e_rows:
        if seq <= group.cursor_seq:
            tracked_by_seq.setdefault(int(seq), set()).add(mid)
    for payload in pending_runs:
        for raw_msg in payload.get("messages", []):
            raw_seq = raw_msg.get("seq")
            raw_id = raw_msg.get("id")
            if (
                isinstance(raw_seq, int)
                and 0 < raw_seq <= group.cursor_seq
                and isinstance(raw_id, str)
            ):
                try:
                    tracked_by_seq.setdefault(raw_seq, set()).add(UUID(raw_id))
                except ValueError:
                    continue

    if not tracked_by_seq:
        return True

    min_tracked = min(tracked_by_seq)

    client = deps.messaging_for_agent(group.agent_sub)
    after = max(0, min_tracked - 1)
    seen_seqs: set[int] = set()
    redacted_ids: set[UUID] = set()

    while after < group.cursor_seq:
        try:
            page = await client.history(group.conversation_id, after=after, limit=100)
        except MessagingUnavailable:
            ctx = await deps.core.group_context(group.id)
            if ctx is None:
                return True
            if strict:
                raise MessagingRetryable(
                    "group temporarily unreadable during redaction scan"
                ) from None
            return False
        except MessagingRetryable:
            if strict:
                raise
            return False

        if not page.messages:
            break

        for msg in page.messages:
            if msg.seq > group.cursor_seq:
                break
            seen_seqs.add(msg.seq)
            if msg.is_redacted and msg.seq in tracked_by_seq:
                redacted_ids.add(msg.id)

        last_in_page = page.messages[-1].seq
        if last_in_page <= after or last_in_page >= group.cursor_seq or len(page.messages) < 100:
            break
        after = last_in_page

    for seq, mids in tracked_by_seq.items():
        if seq not in seen_seqs:
            redacted_ids.update(mids)

    for mid in redacted_ids:
        await handle_redaction(group.id, mid, deps, now=now)

    return True


async def _scan_missed_personal_dm_redactions(
    dm: PersonalDm,
    deps: Deps,
    *,
    now: datetime,
    strict: bool,
) -> bool:
    """Scan pending personal_dm_turn messages (`<= cursor_seq`) for missed redactions."""
    if dm.cursor_seq <= 0:
        return True

    async with deps.session_factory() as session:
        pending_runs = list(
            (
                await session.execute(
                    select(Run.payload).where(
                        Run.personal_dm_user_id == dm.user_id,
                        Run.status == "pending",
                        Run.kind == "personal_dm_turn",
                    )
                )
            )
            .scalars()
            .all()
        )

    tracked_by_seq: dict[int, set[UUID]] = {}
    for payload in pending_runs:
        for raw_msg in payload.get("messages", []):
            raw_seq = raw_msg.get("seq")
            raw_id = raw_msg.get("id")
            if (
                isinstance(raw_seq, int)
                and 0 < raw_seq <= dm.cursor_seq
                and isinstance(raw_id, str)
            ):
                try:
                    tracked_by_seq.setdefault(raw_seq, set()).add(UUID(raw_id))
                except ValueError:
                    continue

    if not tracked_by_seq:
        return True

    client = deps.messaging_for_agent(dm.agent_sub)
    after = max(0, min(tracked_by_seq) - 1)
    seen_seqs: set[int] = set()
    redacted_ids: set[UUID] = set()

    while after < dm.cursor_seq:
        try:
            page = await client.history(dm.conversation_id, after=after, limit=100)
        except CorePermissionDenied:
            deps.tokens.invalidate(dm.agent_sub)
            logger.info("personal_dm_permission_revoked_during_redaction_scan")
            if strict:
                raise
            return False
        except MessagingUnavailable:
            try:
                ctx = await deps.core.user_context(dm.user_id, actor_id=dm.user_id)
            except CorePermissionDenied:
                return True
            except CoreUnavailable:
                if strict:
                    raise
                return False
            if ctx is None or not ctx.eligible:
                return True
            if strict:
                raise MessagingRetryable("personal dm unreadable during redaction scan") from None
            return False
        except MessagingRetryable:
            if strict:
                raise
            return False

        if not page.messages:
            break

        for msg in page.messages:
            if msg.seq > dm.cursor_seq:
                break
            seen_seqs.add(msg.seq)
            if msg.is_redacted and msg.seq in tracked_by_seq:
                redacted_ids.add(msg.id)

        last_in_page = page.messages[-1].seq
        if last_in_page <= after or last_in_page >= dm.cursor_seq or len(page.messages) < 100:
            break
        after = last_in_page

    for seq, mids in tracked_by_seq.items():
        if seq not in seen_seqs:
            redacted_ids.update(mids)

    for mid in redacted_ids:
        await handle_personal_dm_redaction(dm.user_id, mid, deps, now=now)

    return True


async def poll_group_detailed(
    group_id: str,
    deps: Deps,
    *,
    now: datetime,
    strict: bool = False,
    max_question_age_seconds: int | None = None,
    reconcile_deleted: bool = False,
    scan_redactions: bool = False,
) -> PollOutcome:
    """Page forward from max(cursor_seq, agent_joined_seq) until caught up."""
    async with deps.session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == group_id))
        ).scalar_one_or_none()
    if group is None:
        return PollOutcome(processed=0, caught_up=True, removed=True)

    if scan_redactions:
        ok = await _scan_missed_redactions(group, deps, now=now, strict=strict)
        if not ok:
            return PollOutcome(processed=0, caught_up=False)

    client = deps.messaging_for_agent(group.agent_sub)
    after = max(group.cursor_seq, group.agent_joined_seq)
    total = 0

    while True:
        try:
            page = await client.history(group.conversation_id, after=after, limit=100)
        except MessagingUnavailable:
            logger.warning("assistant_not_member group_id=%s", group_id)
            if reconcile_deleted:
                try:
                    ctx = await deps.core.group_context(group_id)
                except CoreUnavailable:
                    if strict:
                        raise
                    return PollOutcome(processed=total, caught_up=False)
                if ctx is None:
                    await handle_group_removed(group_id, deps)
                    return PollOutcome(processed=total, caught_up=True, removed=True)
                if strict:
                    raise MessagingRetryable(
                        "active group unreadable during strict resync"
                    ) from None
                return PollOutcome(processed=total, caught_up=False)
            return PollOutcome(processed=total, caught_up=True)
        except MessagingRetryable:
            logger.warning("messaging_unavailable group_id=%s", group_id)
            if strict:
                raise
            return PollOutcome(processed=total, caught_up=False)

        if not page.messages:
            return PollOutcome(processed=total, caught_up=True)

        try:
            total += await ingest_messages(
                group_id,
                page.messages,
                deps,
                now=now,
                advance_cursor=True,
                skip_already_seen=True,
                max_question_age_seconds=max_question_age_seconds,
            )
        except CoreUnavailable:
            logger.warning("core_unavailable group_id=%s", group_id)
            if strict:
                raise
            return PollOutcome(processed=total, caught_up=False)

        after = page.messages[-1].seq
        if len(page.messages) < 100 or after >= page.last_seq:
            return PollOutcome(processed=total, caught_up=True)


async def poll_personal_dm_detailed(
    user_id: str,
    deps: Deps,
    *,
    now: datetime,
    strict: bool = False,
    max_age_seconds: int | None = None,
    reconcile_deleted: bool = False,
    scan_redactions: bool = False,
) -> PollOutcome:
    """Page forward a Personal DM's Messaging history from max(cursor_seq, agent_joined_seq)."""
    async with deps.session_factory() as session:
        dm = (
            await session.execute(select(PersonalDm).where(PersonalDm.user_id == user_id))
        ).scalar_one_or_none()
    if dm is None:
        return PollOutcome(processed=0, caught_up=True, removed=True)

    if scan_redactions:
        ok = await _scan_missed_personal_dm_redactions(dm, deps, now=now, strict=strict)
        if not ok:
            return PollOutcome(processed=0, caught_up=False)

    client = deps.messaging_for_agent(dm.agent_sub)
    after = max(dm.cursor_seq, dm.agent_joined_seq)
    total = 0

    while True:
        try:
            page = await client.history(dm.conversation_id, after=after, limit=100)
        except CorePermissionDenied:
            deps.tokens.invalidate(dm.agent_sub)
            logger.info("personal_dm_permission_revoked_during_poll")
            if strict:
                raise
            return PollOutcome(processed=total, caught_up=False)
        except MessagingUnavailable:
            logger.warning("personal_dm_not_member")
            if reconcile_deleted:
                try:
                    ctx = await deps.core.user_context(user_id, actor_id=user_id)
                except CorePermissionDenied:
                    await handle_personal_dm_removed(user_id, deps, now=now)
                    return PollOutcome(processed=total, caught_up=True, removed=True)
                except CoreUnavailable:
                    if strict:
                        raise
                    return PollOutcome(processed=total, caught_up=False)
                if ctx is None or not ctx.eligible:
                    await handle_personal_dm_removed(user_id, deps, now=now)
                    return PollOutcome(processed=total, caught_up=True, removed=True)
                if strict:
                    raise MessagingRetryable(
                        "active personal dm unreadable during strict resync"
                    ) from None
                return PollOutcome(processed=total, caught_up=False)
            return PollOutcome(processed=total, caught_up=True)
        except MessagingRetryable:
            logger.warning("messaging_unavailable_personal_dm")
            if strict:
                raise
            return PollOutcome(processed=total, caught_up=False)

        if not page.messages:
            return PollOutcome(processed=total, caught_up=True)

        total += await ingest_personal_dm_messages(
            user_id,
            page.messages,
            deps,
            now=now,
            advance_cursor=True,
            skip_already_seen=True,
            max_age_seconds=max_age_seconds,
        )

        after = page.messages[-1].seq
        if len(page.messages) < 100 or after >= page.last_seq:
            return PollOutcome(processed=total, caught_up=True)


async def poll_group(
    group_id: str,
    deps: Deps,
    *,
    now: datetime,
    strict: bool = False,
    max_question_age_seconds: int | None = None,
) -> int:
    """Page forward from max(cursor_seq, agent_joined_seq) and return processed count."""
    outcome = await poll_group_detailed(
        group_id,
        deps,
        now=now,
        strict=strict,
        max_question_age_seconds=max_question_age_seconds,
    )
    return outcome.processed


async def poll_all(deps: Deps, *, now: datetime) -> int:
    """Poll every registered group and Personal DM using the cursor-polling fallback transport."""
    async with deps.session_factory() as session:
        group_ids = list((await session.execute(select(Group.id))).scalars().all())
        dm_user_ids = list((await session.execute(select(PersonalDm.user_id))).scalars().all())
    total = 0
    for group_id in group_ids:
        total += await poll_group(group_id, deps, now=now)
    for user_id in dm_user_ids:
        outcome = await poll_personal_dm_detailed(user_id, deps, now=now)
        total += outcome.processed
    return total
