"""Group- and org-scoped knowledge and escalation persistence helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, cast, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.messaging.models import ChatMessage


class KnowledgeError(Exception):
    """Raised on invalid, inactive, or cross-group knowledge mutations."""


async def active_items(session: AsyncSession, group_id: str) -> list[KnowledgeItem]:
    """Return all active (non-superseded, non-removed) knowledge items for one group."""
    stmt = (
        select(KnowledgeItem)
        .where(
            KnowledgeItem.group_id == group_id,
            KnowledgeItem.superseded_by.is_(None),
            KnowledgeItem.removed_at.is_(None),
        )
        .order_by(KnowledgeItem.id.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def active_org_activity_items(
    session: AsyncSession,
    org_id: str,
    activity_ids: Sequence[int],
    *,
    exclude_group_id: str,
) -> list[KnowledgeItem]:
    """Return active knowledge matching `activity_ids` from OTHER groups in the SAME `org_id`."""
    unique_ids = list(dict.fromkeys(activity_ids))
    if not unique_ids:
        return []
    stmt = (
        select(KnowledgeItem)
        .where(
            KnowledgeItem.org_id == org_id,
            KnowledgeItem.group_id != exclude_group_id,
            KnowledgeItem.activity_id.in_(unique_ids),
            KnowledgeItem.superseded_by.is_(None),
            KnowledgeItem.removed_at.is_(None),
        )
        .order_by(KnowledgeItem.id.asc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def add_item(
    session: AsyncSession,
    group_id: str,
    *,
    org_id: str,
    activity_id: int | None,
    topic: str,
    statement: str,
    status: str,
    source: ChatMessage,
    stated_at: datetime,
) -> KnowledgeItem:
    """Insert a new active knowledge item."""
    if status not in ("answer", "pending"):
        raise KnowledgeError(f"invalid status {status!r}")
    item = KnowledgeItem(
        org_id=org_id,
        group_id=group_id,
        activity_id=activity_id,
        topic=topic,
        statement=statement,
        status=status,
        source_message_id=source.id,
        source_seq=source.seq,
        author_sub=source.sub,
        stated_at=stated_at,
    )
    session.add(item)
    await session.flush()
    return item


async def _load_active_for_group(
    session: AsyncSession, group_id: str, item_id: int
) -> KnowledgeItem:
    stmt = select(KnowledgeItem).where(KnowledgeItem.id == item_id).with_for_update()
    old = (await session.execute(stmt)).scalar_one_or_none()
    if old is None or old.group_id != group_id:
        raise KnowledgeError("knowledge item not found in this group")
    if old.superseded_by is not None or old.removed_at is not None:
        raise KnowledgeError("knowledge item is no longer active")
    return old


async def supersede(
    session: AsyncSession,
    group_id: str,
    old_id: int,
    *,
    org_id: str,
    topic: str,
    statement: str,
    status: str,
    activity_id: int | None,
    source: ChatMessage,
    stated_at: datetime,
) -> KnowledgeItem:
    """Supersede an active knowledge item in this group with a newer statement."""
    old = await _load_active_for_group(session, group_id, old_id)
    new_item = await add_item(
        session,
        group_id,
        org_id=org_id,
        activity_id=activity_id if activity_id is not None else old.activity_id,
        topic=topic,
        statement=statement,
        status=status,
        source=source,
        stated_at=stated_at,
    )
    old.superseded_by = new_item.id
    await session.flush()
    return new_item


async def resolve_pending(
    session: AsyncSession,
    group_id: str,
    pending_id: int,
    *,
    statement: str,
    source: ChatMessage,
    stated_at: datetime,
) -> KnowledgeItem:
    """Resolve an active `pending` knowledge item into a new `answer` item."""
    old = await _load_active_for_group(session, group_id, pending_id)
    if old.status != "pending":
        raise KnowledgeError("target knowledge item is not pending")
    new_item = await add_item(
        session,
        group_id,
        org_id=old.org_id,
        activity_id=old.activity_id,
        topic=old.topic,
        statement=statement,
        status="answer",
        source=source,
        stated_at=stated_at,
    )
    old.superseded_by = new_item.id
    await session.flush()
    return new_item


async def remove_item(
    session: AsyncSession,
    group_id: str,
    item_id: int,
    *,
    now: datetime,
) -> bool:
    """Soft-remove an active knowledge item owned by `group_id` (powers inline Undo)."""
    stmt = (
        update(KnowledgeItem)
        .where(
            KnowledgeItem.id == item_id,
            KnowledgeItem.group_id == group_id,
            KnowledgeItem.removed_at.is_(None),
        )
        .values(removed_at=now)
        .returning(KnowledgeItem.id)
    )
    removed_id = (await session.execute(stmt)).scalar_one_or_none()
    return removed_id is not None


async def remove_items_by_source_message(
    session: AsyncSession,
    group_id: str,
    source_message_id: UUID,
    *,
    now: datetime,
) -> int:
    """Soft-remove any active knowledge items sourced from a recalled leader message."""
    stmt = (
        update(KnowledgeItem)
        .where(
            KnowledgeItem.group_id == group_id,
            KnowledgeItem.source_message_id == source_message_id,
            KnowledgeItem.removed_at.is_(None),
        )
        .values(removed_at=now)
        .returning(KnowledgeItem.id)
    )
    ids = (await session.execute(stmt)).scalars().all()
    return len(ids)


async def open_escalation(
    session: AsyncSession,
    group_id: str,
    *,
    kind: str,
    message: ChatMessage,
    topic: str,
    activity_id: int | None,
    asker_sub: str | None,
    knowledge_item_ids: Sequence[int] = (),
    conflict_details: dict[str, Any] | None = None,
) -> tuple[Escalation, bool]:
    """Idempotently open a question or conflict escalation; returns `(row, created)`."""
    insert_stmt = (
        pg_insert(Escalation)
        .values(
            group_id=group_id,
            kind=kind,
            message_id=message.id,
            message_seq=message.seq,
            asker_sub=asker_sub,
            activity_id=activity_id,
            topic=topic,
            knowledge_item_ids=list(knowledge_item_ids),
            conflict_details=conflict_details,
            status="open",
        )
        .on_conflict_do_nothing(
            index_elements=[Escalation.group_id, Escalation.kind, Escalation.message_id]
        )
        .returning(Escalation.id)
    )
    inserted_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    if inserted_id is not None:
        row = (
            await session.execute(select(Escalation).where(Escalation.id == inserted_id))
        ).scalar_one()
        return row, True

    existing = (
        await session.execute(
            select(Escalation).where(
                Escalation.group_id == group_id,
                Escalation.kind == kind,
                Escalation.message_id == message.id,
            )
        )
    ).scalar_one()
    return existing, False


async def open_escalations(
    session: AsyncSession,
    group_id: str,
    *,
    kind: str | None = None,
) -> list[Escalation]:
    """List open escalations for a group, optionally filtered by `kind`."""
    stmt = select(Escalation).where(
        Escalation.group_id == group_id,
        Escalation.status == "open",
    )
    if kind is not None:
        stmt = stmt.where(Escalation.kind == kind)
    stmt = stmt.order_by(Escalation.id.asc())
    return list((await session.execute(stmt)).scalars().all())


async def close_escalation(
    session: AsyncSession,
    group_id: str,
    escalation_id: int,
    *,
    reason: str,
    now: datetime,
) -> bool:
    """Close an open escalation once; returns False if already closed or foreign."""
    stmt = (
        update(Escalation)
        .where(
            Escalation.id == escalation_id,
            Escalation.group_id == group_id,
            Escalation.status == "open",
        )
        .values(status="closed", closed_reason=reason, closed_at=now)
        .returning(Escalation.id)
    )
    closed_id = (await session.execute(stmt)).scalar_one_or_none()
    return closed_id is not None


async def close_escalation_by_message_seq(
    session: AsyncSession,
    group_id: str,
    message_seq: int,
    *,
    reason: str,
    now: datetime,
) -> bool:
    """Close an open question escalation matching `message_seq` (leader direct reply)."""
    stmt = (
        update(Escalation)
        .where(
            Escalation.group_id == group_id,
            Escalation.kind == "question",
            Escalation.message_seq == message_seq,
            Escalation.status == "open",
        )
        .values(status="closed", closed_reason=reason, closed_at=now)
        .returning(Escalation.id)
    )
    closed_id = (await session.execute(stmt)).scalar_one_or_none()
    return closed_id is not None


async def conflicts_touching(
    session: AsyncSession,
    group_id: str,
    item_ids: Iterable[int],
) -> list[Escalation]:
    """Return open conflict escalations in `group_id` whose `knowledge_item_ids` overlap."""
    target = set(item_ids)
    if not target:
        return []
    open_conflicts = await open_escalations(session, group_id, kind="conflict")
    return [esc for esc in open_conflicts if target.intersection(esc.knowledge_item_ids)]


async def open_org_conflicts_touching(
    session: AsyncSession,
    org_id: str,
    item_ids: Iterable[int],
    *,
    exclude_group_id: str | None = None,
) -> list[Escalation]:
    """Return open conflict escalations in `org_id` overlapping `item_ids`."""
    target = list(dict.fromkeys(item_ids))
    if not target:
        return []
    stmt = (
        select(Escalation)
        .join(Group, Group.id == Escalation.group_id)
        .where(
            Group.org_id == org_id,
            Escalation.kind == "conflict",
            Escalation.status == "open",
            Escalation.knowledge_item_ids.bool_op("&&")(cast(target, ARRAY(BigInteger))),
        )
        .order_by(Escalation.id.asc())
    )
    if exclude_group_id is not None:
        stmt = stmt.where(Escalation.group_id != exclude_group_id)
    return list((await session.execute(stmt)).scalars().all())
