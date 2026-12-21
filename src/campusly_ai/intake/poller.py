"""Cursor-polling fallback intake transport (and history resync helper after 410)."""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import select

from campusly_ai.core.client import CoreUnavailable
from campusly_ai.db.models import Group
from campusly_ai.deps import Deps
from campusly_ai.intake.handler import ingest_messages
from campusly_ai.messaging.client import MessagingRetryable, MessagingUnavailable

logger = logging.getLogger(__name__)


async def poll_group(group_id: str, deps: Deps, *, now: datetime) -> int:
    """Page forward from max(cursor_seq, agent_joined_seq) until caught up."""
    async with deps.session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == group_id))
        ).scalar_one_or_none()
    if group is None:
        return 0

    client = deps.messaging_for_agent(group.agent_sub)
    after = max(group.cursor_seq, group.agent_joined_seq)
    total = 0

    while True:
        try:
            page = await client.history(group.conversation_id, after=after, limit=100)
        except MessagingUnavailable:
            logger.warning("assistant_not_member group_id=%s", group_id)
            return total
        except MessagingRetryable:
            logger.warning("messaging_unavailable group_id=%s", group_id)
            return total

        if not page.messages:
            return total

        try:
            total += await ingest_messages(
                group_id,
                page.messages,
                deps,
                now=now,
                advance_cursor=True,
            )
        except CoreUnavailable:
            logger.warning("core_unavailable group_id=%s", group_id)
            return total

        after = page.messages[-1].seq
        if len(page.messages) < 100 or after >= page.last_seq:
            return total


async def poll_all(deps: Deps, *, now: datetime) -> int:
    """Poll every registered group using the cursor-polling fallback transport."""
    async with deps.session_factory() as session:
        group_ids = list((await session.execute(select(Group.id))).scalars().all())
    total = 0
    for group_id in group_ids:
        total += await poll_group(group_id, deps, now=now)
    return total
