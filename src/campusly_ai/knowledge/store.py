"""Group- and org-scoped knowledge and escalation persistence helpers."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import BigInteger, and_, cast, or_, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.messaging.models import ChatMessage

MAX_CLARIFICATION_CHARS = 600


class KnowledgeError(Exception):
    """Raised on invalid, inactive, or cross-group knowledge mutations."""


class KnowledgeNotFoundError(KnowledgeError):
    """Raised when a target knowledge item does not exist in the specified group."""


class KnowledgeInactiveError(KnowledgeError):
    """Raised when a mutation targets a superseded or removed knowledge item."""


class KnowledgeClientKeyConflictError(KnowledgeError):
    """Raised when a PATCH client_key collides with an unrelated knowledge item."""


class EscalationNotFoundError(KnowledgeError):
    """Raised when a target escalation does not exist in the specified group."""


class EscalationNotQuestionError(KnowledgeError):
    """Raised when attempting to answer a non-question (e.g. conflict) escalation."""


class EscalationAlreadyClosedError(KnowledgeError):
    """Raised when attempting to dismiss or answer an escalation already closed."""


class ConflictNotFoundError(KnowledgeError):
    """Raised when a target conflict does not exist in the specified group."""


class ConflictAlreadyClosedError(KnowledgeError):
    """Raised when attempting to resolve a conflict that is no longer open."""


class ConflictResolutionError(KnowledgeError):
    """Raised when a conflict resolution request violates domain or ownership invariants."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class ResolvedConflictResult:
    """Outcome of a DB-only 1-tap conflict resolution."""

    conflict: Escalation
    clarification_suggestion: str
    closed_related_conflict_ids: list[int]


@dataclass(frozen=True)
class AnswerEscalationResult:
    """Outcome of close-first escalation answering."""

    escalation: Escalation
    knowledge_item_id: int | None


def is_core_conflict(esc: Escalation) -> bool:
    """Return True when a conflict escalation disputes a Core-owned activity fact."""
    details = esc.conflict_details or {}
    return bool(details.get("core_field") or details.get("core_value"))


def _truncate_suggestion(text: str, limit: int = MAX_CLARIFICATION_CHARS) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def build_clarification_suggestion(
    *,
    topic: str,
    action: Literal["choose_item", "confirm_core"],
    winning_statement: str | None = None,
    core_field: Any = None,
    core_value: Any = None,
) -> str:
    """Build a deterministic, editable chat clarification template (never auto-posted)."""
    clean_topic = " ".join(topic.split()) or "this topic"
    if action == "choose_item":
        stmt = " ".join((winning_statement or "").split())
        return _truncate_suggestion(f"Quick update on {clean_topic}: {stmt}")

    field_str = " ".join(str(core_field).replace("_", " ").split()) if core_field else ""
    value_str = " ".join(str(core_value).split()) if core_value else ""
    if field_str and value_str:
        return _truncate_suggestion(
            f"Quick update on {clean_topic}: the activity page is correct "
            f"({field_str}: {value_str})."
        )
    if value_str:
        return _truncate_suggestion(
            f"Quick update on {clean_topic}: the activity page is correct ({value_str})."
        )
    return _truncate_suggestion(
        f"Quick update on {clean_topic}: the details on the activity page are correct."
    )


async def active_items(
    session: AsyncSession,
    group_id: str,
    *,
    source_message_id: UUID | None = None,
    activity_id: int | None = None,
    status: str | None = None,
    cursor: int | None = None,
    limit: int | None = None,
) -> list[KnowledgeItem]:
    """Return active (non-superseded, non-removed) knowledge items for one group."""
    stmt = select(KnowledgeItem).where(
        KnowledgeItem.group_id == group_id,
        KnowledgeItem.superseded_by.is_(None),
        KnowledgeItem.removed_at.is_(None),
    )
    if source_message_id is not None:
        stmt = stmt.where(KnowledgeItem.source_message_id == source_message_id)
    if activity_id is not None:
        stmt = stmt.where(KnowledgeItem.activity_id == activity_id)
    if status is not None:
        stmt = stmt.where(KnowledgeItem.status == status)
    if cursor is not None:
        stmt = stmt.where(KnowledgeItem.id > cursor)
    stmt = stmt.order_by(KnowledgeItem.id.asc())
    if limit is not None:
        stmt = stmt.limit(limit)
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
    """Insert a new active chat-sourced knowledge item."""
    if status not in ("answer", "pending"):
        raise KnowledgeError(f"invalid status {status!r}")
    item = KnowledgeItem(
        org_id=org_id,
        group_id=group_id,
        activity_id=activity_id,
        topic=topic,
        statement=statement,
        status=status,
        source_kind="chat",
        source_message_id=source.id,
        source_seq=source.seq,
        author_sub=source.sub,
        stated_at=stated_at,
    )
    session.add(item)
    await session.flush()
    return item


async def active_items_for_groups(
    session: AsyncSession,
    group_ids: Sequence[str],
    *,
    q: str | None = None,
    limit: int = 100,
) -> list[KnowledgeItem]:
    """Return active knowledge items across authorized `group_ids` with optional text filter."""
    unique_ids = list(dict.fromkeys(group_ids))
    if not unique_ids:
        return []
    stmt = select(KnowledgeItem).where(
        KnowledgeItem.group_id.in_(unique_ids),
        KnowledgeItem.superseded_by.is_(None),
        KnowledgeItem.removed_at.is_(None),
    )
    if q is not None and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pat = f"%{escaped}%"
        stmt = stmt.where(
            or_(
                KnowledgeItem.topic.ilike(pat, escape="\\"),
                KnowledgeItem.statement.ilike(pat, escape="\\"),
            )
        )
    stmt = stmt.order_by(KnowledgeItem.group_id.asc(), KnowledgeItem.id.asc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def list_escalations_for_groups(
    session: AsyncSession,
    group_ids: Sequence[str],
    *,
    status: Literal["open", "closed", "all"] = "open",
    limit: int = 100,
) -> list[Escalation]:
    """Return escalations across authorized `group_ids`, ordered deterministically."""
    unique_ids = list(dict.fromkeys(group_ids))
    if not unique_ids:
        return []
    stmt = select(Escalation).where(Escalation.group_id.in_(unique_ids))
    if status != "all":
        stmt = stmt.where(Escalation.status == status)
    stmt = stmt.order_by(Escalation.id.asc()).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def add_manual_item(
    session: AsyncSession,
    group_id: str,
    *,
    org_id: str,
    activity_id: int | None,
    topic: str,
    statement: str,
    status: str,
    author_sub: str,
    stated_at: datetime,
    client_key: str | None = None,
) -> KnowledgeItem:
    """Insert a new active manual knowledge item created from the Leader Panel."""
    if status not in ("answer", "pending"):
        raise KnowledgeError(f"invalid status {status!r}")
    item = KnowledgeItem(
        org_id=org_id,
        group_id=group_id,
        activity_id=activity_id,
        topic=topic,
        statement=statement,
        status=status,
        source_kind="manual",
        source_message_id=None,
        source_seq=None,
        author_sub=author_sub,
        stated_at=stated_at,
        client_key=client_key,
    )
    session.add(item)
    await session.flush()
    return item


async def add_manual_item_idempotent(
    session: AsyncSession,
    group_id: str,
    *,
    org_id: str,
    activity_id: int | None,
    topic: str,
    statement: str,
    status: str,
    author_sub: str,
    stated_at: datetime,
    client_key: str | None = None,
) -> tuple[KnowledgeItem, bool]:
    """Insert a manual knowledge item idempotently when `client_key` is provided.

    Returns `(item, created)` where `created=False` indicates replay of an existing
    `(group_id, client_key)` row.
    """
    if status not in ("answer", "pending"):
        raise KnowledgeError(f"invalid status {status!r}")
    if client_key is None:
        item = await add_manual_item(
            session,
            group_id,
            org_id=org_id,
            activity_id=activity_id,
            topic=topic,
            statement=statement,
            status=status,
            author_sub=author_sub,
            stated_at=stated_at,
        )
        return item, True

    insert_stmt = (
        pg_insert(KnowledgeItem)
        .values(
            org_id=org_id,
            group_id=group_id,
            activity_id=activity_id,
            topic=topic,
            statement=statement,
            status=status,
            source_kind="manual",
            source_message_id=None,
            source_seq=None,
            author_sub=author_sub,
            stated_at=stated_at,
            client_key=client_key,
        )
        .on_conflict_do_nothing(
            index_elements=[KnowledgeItem.group_id, KnowledgeItem.client_key],
            index_where=text("client_key IS NOT NULL"),
        )
        .returning(KnowledgeItem.id)
    )
    inserted_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    if inserted_id is not None:
        row = (
            await session.execute(select(KnowledgeItem).where(KnowledgeItem.id == inserted_id))
        ).scalar_one()
        return row, True

    existing = (
        await session.execute(
            select(KnowledgeItem).where(
                KnowledgeItem.group_id == group_id,
                KnowledgeItem.client_key == client_key,
            )
        )
    ).scalar_one()
    return existing, False


async def _load_active_for_group(
    session: AsyncSession, group_id: str, item_id: int
) -> KnowledgeItem:
    stmt = select(KnowledgeItem).where(KnowledgeItem.id == item_id).with_for_update()
    old = (await session.execute(stmt)).scalar_one_or_none()
    if old is None or old.group_id != group_id:
        raise KnowledgeNotFoundError("knowledge item not found in this group")
    if old.superseded_by is not None or old.removed_at is not None:
        raise KnowledgeInactiveError("knowledge item is no longer active")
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
    """Supersede an active knowledge item in this group with a newer chat statement."""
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


async def supersede_manual(
    session: AsyncSession,
    group_id: str,
    old_id: int,
    *,
    topic: str | None = None,
    statement: str | None = None,
    status: str | None = None,
    activity_id: int | None = None,
    update_activity_id: bool = False,
    author_sub: str | None = None,
    client_key: str | None = None,
    now: datetime,
    actor_id: str | None = None,
) -> tuple[KnowledgeItem, list[int]]:
    """Supersede an active local item with a manual Leader Panel edit and resolve org conflicts.

    When `client_key` is provided and `old_id` was already superseded by a replacement carrying
    the same `client_key`, returns that replacement idempotently (`closed_conflict_ids=[]`).
    """
    stmt = select(KnowledgeItem).where(KnowledgeItem.id == old_id).with_for_update()
    old = (await session.execute(stmt)).scalar_one_or_none()
    if old is None or old.group_id != group_id:
        raise KnowledgeNotFoundError("knowledge item not found in this group")
    if old.superseded_by is not None:
        if client_key is not None:
            replacement = (
                await session.execute(
                    select(KnowledgeItem).where(
                        KnowledgeItem.id == old.superseded_by,
                        KnowledgeItem.group_id == group_id,
                    )
                )
            ).scalar_one_or_none()
            if replacement is not None and replacement.client_key == client_key:
                return replacement, []
        raise KnowledgeInactiveError("knowledge item is no longer active")
    if old.removed_at is not None:
        raise KnowledgeInactiveError("knowledge item is no longer active")

    if client_key is not None:
        collision = (
            await session.execute(
                select(KnowledgeItem.id).where(
                    KnowledgeItem.group_id == group_id,
                    KnowledgeItem.client_key == client_key,
                )
            )
        ).scalar_one_or_none()
        if collision is not None:
            raise KnowledgeClientKeyConflictError("client_key already belongs to another item")

    new_item = await add_manual_item(
        session,
        group_id,
        org_id=old.org_id,
        activity_id=activity_id if update_activity_id else old.activity_id,
        topic=topic if topic is not None else old.topic,
        statement=statement if statement is not None else old.statement,
        status=status if status is not None else old.status,
        author_sub=author_sub if author_sub is not None else old.author_sub,
        stated_at=now,
        client_key=client_key,
    )
    old.superseded_by = new_item.id
    await session.flush()

    touched = await open_org_conflicts_touching(
        session,
        old.org_id,
        [old.id],
        for_update=True,
    )
    closed_ids: list[int] = []
    for conflict in touched:
        conflict.status = "closed"
        conflict.closed_reason = "resolved"
        conflict.closed_at = now
        conflict.closed_by = actor_id
        conflict.resolution = {
            "action": "item_superseded",
            "superseded_item_id": old.id,
            "replacement_item_id": new_item.id,
        }
        closed_ids.append(conflict.id)
    if closed_ids:
        await session.flush()
    return new_item, closed_ids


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


async def _close_conflicts_for_removed_items(
    session: AsyncSession,
    *,
    org_id: str,
    removed_item_ids: Sequence[int],
    reason: Literal["item_removed", "retracted"],
    now: datetime,
    closed_by: str | None = None,
    exclude_conflict_ids: Iterable[int] = (),
) -> list[int]:
    """Close org-wide open conflicts that no longer have enough active conflicting items."""
    if not removed_item_ids:
        return []
    excluded = set(exclude_conflict_ids)
    candidates = await open_org_conflicts_touching(
        session,
        org_id,
        removed_item_ids,
        for_update=True,
    )
    candidates = [c for c in candidates if c.id not in excluded]
    if not candidates:
        return []

    all_referenced_ids = list(
        dict.fromkeys(iid for conf in candidates for iid in conf.knowledge_item_ids)
    )
    active_ids: set[int] = set()
    if all_referenced_ids:
        active_rows = (
            await session.execute(
                select(KnowledgeItem.id).where(
                    KnowledgeItem.id.in_(all_referenced_ids),
                    KnowledgeItem.superseded_by.is_(None),
                    KnowledgeItem.removed_at.is_(None),
                )
            )
        ).scalars()
        active_ids = set(active_rows.all())

    closed_ids: list[int] = []
    for conf in candidates:
        remaining_active = [iid for iid in conf.knowledge_item_ids if iid in active_ids]
        should_close = (
            len(remaining_active) == 0 if is_core_conflict(conf) else len(remaining_active) < 2
        )
        if not should_close:
            continue
        conf.status = "closed"
        conf.closed_reason = reason
        conf.closed_at = now
        conf.closed_by = closed_by
        closed_ids.append(conf.id)

    if closed_ids:
        await session.flush()
    return closed_ids


async def undo_item(
    session: AsyncSession,
    group_id: str,
    item_id: int,
    *,
    now: datetime,
    actor_id: str | None = None,
) -> tuple[bool, list[int]]:
    """Soft-remove a local item (Leader Panel / inline Undo) and close orphaned org conflicts.

    Returns `(removed_now, closed_conflict_ids)`. Re-deleting an already removed item is
    idempotent and returns `(False, [])`. Superseded items raise `KnowledgeInactiveError`.
    """
    stmt = (
        select(KnowledgeItem)
        .where(KnowledgeItem.id == item_id, KnowledgeItem.group_id == group_id)
        .with_for_update()
    )
    item = (await session.execute(stmt)).scalar_one_or_none()
    if item is None:
        raise KnowledgeNotFoundError("knowledge item not found in this group")
    if item.removed_at is not None:
        return False, []
    if item.superseded_by is not None:
        raise KnowledgeInactiveError("knowledge item was already superseded")

    item.removed_at = now
    item.removed_by = actor_id
    await session.flush()

    closed_ids = await _close_conflicts_for_removed_items(
        session,
        org_id=item.org_id,
        removed_item_ids=[item.id],
        reason="item_removed",
        now=now,
        closed_by=actor_id,
    )
    return True, closed_ids


async def remove_item(
    session: AsyncSession,
    group_id: str,
    item_id: int,
    *,
    now: datetime,
    removed_by: str | None = None,
) -> bool:
    """Soft-remove an active knowledge item owned by `group_id` and reconcile org conflicts."""
    stmt = (
        select(KnowledgeItem)
        .where(
            KnowledgeItem.id == item_id,
            KnowledgeItem.group_id == group_id,
            KnowledgeItem.removed_at.is_(None),
            KnowledgeItem.superseded_by.is_(None),
        )
        .with_for_update()
    )
    item = (await session.execute(stmt)).scalar_one_or_none()
    if item is None:
        return False

    item.removed_at = now
    item.removed_by = removed_by
    await session.flush()

    await _close_conflicts_for_removed_items(
        session,
        org_id=item.org_id,
        removed_item_ids=[item.id],
        reason="item_removed",
        now=now,
        closed_by=removed_by,
    )
    return True


async def remove_items_by_source_message(
    session: AsyncSession,
    group_id: str,
    source_message_id: UUID,
    *,
    now: datetime,
) -> int:
    """Soft-remove knowledge from a recalled message and close retracted escalations/conflicts."""
    # Strict lock order: knowledge_items (id ASC) first, escalations (id ASC) second.
    item_stmt = (
        select(KnowledgeItem)
        .where(
            KnowledgeItem.group_id == group_id,
            KnowledgeItem.source_message_id == source_message_id,
            KnowledgeItem.removed_at.is_(None),
        )
        .order_by(KnowledgeItem.id.asc())
        .with_for_update()
    )
    items = list((await session.execute(item_stmt)).scalars().all())
    removed_ids: list[int] = []
    org_id: str | None = None
    for item in items:
        item.removed_at = now
        removed_ids.append(item.id)
        org_id = item.org_id
    if removed_ids:
        await session.flush()

    if org_id is None:
        org_id = (
            await session.execute(select(Group.org_id).where(Group.id == group_id))
        ).scalar_one_or_none()

    # Lock all candidate escalations (direct message escalations + org-wide conflicts
    # touching removed_ids) in ONE ascending-id query to prevent out-of-order deadlocks.
    direct_cond = and_(
        Escalation.group_id == group_id,
        Escalation.message_id == source_message_id,
        Escalation.status == "open",
    )
    if org_id is not None and removed_ids:
        org_conflict_cond = and_(
            Group.org_id == org_id,
            Escalation.kind == "conflict",
            Escalation.status == "open",
            Escalation.knowledge_item_ids.bool_op("&&")(cast(removed_ids, ARRAY(BigInteger))),
        )
        esc_stmt = (
            select(Escalation)
            .join(Group, Group.id == Escalation.group_id)
            .where(or_(direct_cond, org_conflict_cond))
            .order_by(Escalation.id.asc())
            .with_for_update(of=Escalation)
        )
    else:
        esc_stmt = (
            select(Escalation).where(direct_cond).order_by(Escalation.id.asc()).with_for_update()
        )

    candidate_escalations = list((await session.execute(esc_stmt)).scalars().all())
    indirect_conflicts: list[Escalation] = []
    changed = False
    for esc in candidate_escalations:
        if esc.group_id == group_id and esc.message_id == source_message_id:
            esc.status = "closed"
            esc.closed_reason = "retracted"
            esc.closed_at = now
            changed = True
        else:
            indirect_conflicts.append(esc)

    if indirect_conflicts:
        all_referenced_ids = list(
            dict.fromkeys(iid for conf in indirect_conflicts for iid in conf.knowledge_item_ids)
        )
        active_ids: set[int] = set()
        if all_referenced_ids:
            active_rows = (
                await session.execute(
                    select(KnowledgeItem.id).where(
                        KnowledgeItem.id.in_(all_referenced_ids),
                        KnowledgeItem.superseded_by.is_(None),
                        KnowledgeItem.removed_at.is_(None),
                    )
                )
            ).scalars()
            active_ids = set(active_rows.all())

        for conf in indirect_conflicts:
            remaining_active = [iid for iid in conf.knowledge_item_ids if iid in active_ids]
            should_close = (
                len(remaining_active) == 0 if is_core_conflict(conf) else len(remaining_active) < 2
            )
            if not should_close:
                continue
            conf.status = "closed"
            conf.closed_reason = "retracted"
            conf.closed_at = now
            changed = True

    if changed:
        await session.flush()

    return len(removed_ids)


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


async def list_escalations(
    session: AsyncSession,
    group_id: str,
    *,
    status: Literal["open", "closed", "all"] = "open",
    kind: Literal["question", "conflict"] | None = None,
    limit: int | None = None,
) -> list[Escalation]:
    """List escalations for a group filtered by status and optional kind."""
    stmt = select(Escalation).where(Escalation.group_id == group_id)
    if status != "all":
        stmt = stmt.where(Escalation.status == status)
    if kind is not None:
        stmt = stmt.where(Escalation.kind == kind)
    stmt = stmt.order_by(Escalation.id.asc())
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def close_escalation(
    session: AsyncSession,
    group_id: str,
    escalation_id: int,
    *,
    reason: str,
    now: datetime,
    closed_by: str | None = None,
) -> bool:
    """Close an open escalation once; returns False if already closed or foreign."""
    stmt = (
        update(Escalation)
        .where(
            Escalation.id == escalation_id,
            Escalation.group_id == group_id,
            Escalation.status == "open",
        )
        .values(status="closed", closed_reason=reason, closed_at=now, closed_by=closed_by)
        .returning(Escalation.id)
    )
    closed_id = (await session.execute(stmt)).scalar_one_or_none()
    return closed_id is not None


async def dismiss_escalation(
    session: AsyncSession,
    group_id: str,
    escalation_id: int,
    *,
    now: datetime,
    actor_id: str | None = None,
) -> Escalation:
    """Dismiss an open escalation (idempotent on already-dismissed; 409 if closed otherwise)."""
    stmt = (
        select(Escalation)
        .where(Escalation.id == escalation_id, Escalation.group_id == group_id)
        .with_for_update()
    )
    esc = (await session.execute(stmt)).scalar_one_or_none()
    if esc is None:
        raise EscalationNotFoundError("escalation not found in this group")
    if esc.status == "closed":
        if esc.closed_reason == "dismissed":
            return esc
        raise EscalationAlreadyClosedError("escalation already closed")

    esc.status = "closed"
    esc.closed_reason = "dismissed"
    esc.closed_at = now
    esc.closed_by = actor_id
    await session.flush()
    return esc


async def answer_escalation(
    session: AsyncSession,
    group_id: str,
    escalation_id: int,
    *,
    org_id: str,
    idempotency_key: str,
    reply_text: str,
    post_reply_to_group: bool,
    save_to_knowledge: bool,
    topic: str | None = None,
    statement: str | None = None,
    activity_id: int | None = None,
    author_sub: str | None = None,
    now: datetime,
    actor_id: str | None = None,
) -> AnswerEscalationResult:
    """Close an open question escalation first, optionally saving knowledge idempotently.

    Follows strict canonical lock order (`groups` locked by caller -> `knowledge_items` ->
    `escalations`) and replays `200 OK` when `resolution["idempotency_key"] == idempotency_key`.
    """
    existing_kb = (
        await session.execute(
            select(KnowledgeItem)
            .where(
                KnowledgeItem.group_id == group_id,
                KnowledgeItem.client_key == idempotency_key,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    esc = (
        await session.execute(
            select(Escalation)
            .where(Escalation.id == escalation_id, Escalation.group_id == group_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if esc is None:
        raise EscalationNotFoundError("escalation not found in this group")
    if esc.kind != "question":
        raise EscalationNotQuestionError("escalation is not a question")

    if esc.status == "closed":
        if (
            esc.closed_reason == "answered"
            and isinstance(esc.resolution, dict)
            and esc.resolution.get("idempotency_key") == idempotency_key
        ):
            raw_kb_id = esc.resolution.get("knowledge_item_id")
            kb_id = int(raw_kb_id) if isinstance(raw_kb_id, int) else None
            return AnswerEscalationResult(escalation=esc, knowledge_item_id=kb_id)
        raise EscalationAlreadyClosedError("escalation already closed")

    knowledge_item_id: int | None = None
    if save_to_knowledge:
        if existing_kb is not None:
            knowledge_item_id = existing_kb.id
        else:
            resolved_topic = (topic if topic is not None else esc.topic).strip()[:120]
            if not resolved_topic:
                resolved_topic = "General"
            if statement is not None:
                resolved_statement = statement.strip()[:1000]
            else:
                cleaned_reply = reply_text.strip()
                resolved_statement = (
                    cleaned_reply[:999].rstrip() + "…"
                    if len(cleaned_reply) > 1000
                    else cleaned_reply
                )
            resolved_author = (author_sub or actor_id or "").strip()
            if not resolved_author:
                raise KnowledgeError("author_sub or actor_id is required to save knowledge")
            kb_item = await add_manual_item(
                session,
                group_id,
                org_id=org_id,
                activity_id=activity_id if activity_id is not None else esc.activity_id,
                topic=resolved_topic,
                statement=resolved_statement,
                status="answer",
                author_sub=resolved_author,
                stated_at=now,
                client_key=idempotency_key,
            )
            knowledge_item_id = kb_item.id

    esc.status = "closed"
    esc.closed_reason = "answered"
    esc.closed_at = now
    esc.closed_by = actor_id
    esc.resolution = {
        "idempotency_key": idempotency_key,
        "knowledge_item_id": knowledge_item_id,
        "post_reply_to_group": post_reply_to_group,
        "save_to_knowledge": save_to_knowledge,
    }
    await session.flush()
    return AnswerEscalationResult(escalation=esc, knowledge_item_id=knowledge_item_id)


async def resolve_conflict(
    session: AsyncSession,
    group_id: str,
    conflict_id: int,
    *,
    org_id: str,
    action: Literal["choose_item", "confirm_core"],
    winning_item_id: int | None = None,
    idempotency_key: str | None = None,
    now: datetime,
    actor_id: str | None = None,
) -> ResolvedConflictResult:
    """Atomically resolve a local conflict without ever mutating sibling-group items.

    Acquires row locks in strict canonical order:
      1. `knowledge_items` (ascending id)
      2. `escalations` (ascending id)
    to avoid deadlocks with concurrent Undo, redaction, edits, or conflict resolutions.
    """
    preview = (
        await session.execute(
            select(Escalation).where(
                Escalation.id == conflict_id,
                Escalation.group_id == group_id,
                Escalation.kind == "conflict",
            )
        )
    ).scalar_one_or_none()
    if preview is None:
        raise ConflictNotFoundError("conflict not found in this group")

    referenced_ids = sorted(set(preview.knowledge_item_ids))

    # 1. Lock referenced knowledge_items first in ascending id order.
    items_by_id: dict[int, KnowledgeItem] = {}
    if referenced_ids:
        locked_items = (
            await session.execute(
                select(KnowledgeItem)
                .where(KnowledgeItem.id.in_(referenced_ids))
                .order_by(KnowledgeItem.id.asc())
                .with_for_update()
            )
        ).scalars()
        items_by_id = {item.id: item for item in locked_items.all()}

    # 2. Lock target conflict plus any open org conflicts overlapping referenced_ids
    # in one ascending-id query so secondary conflict reconciliation never locks out of order.
    if referenced_ids:
        esc_stmt = (
            select(Escalation)
            .join(Group, Group.id == Escalation.group_id)
            .where(
                or_(
                    and_(Escalation.id == conflict_id, Escalation.group_id == group_id),
                    and_(
                        Group.org_id == org_id,
                        Escalation.kind == "conflict",
                        Escalation.status == "open",
                        Escalation.knowledge_item_ids.bool_op("&&")(
                            cast(referenced_ids, ARRAY(BigInteger))
                        ),
                    ),
                )
            )
            .order_by(Escalation.id.asc())
            .with_for_update(of=Escalation)
        )
        locked_escs = list((await session.execute(esc_stmt)).scalars().all())
        conflict = next((e for e in locked_escs if e.id == conflict_id), None)
    else:
        conflict = (
            await session.execute(
                select(Escalation)
                .where(
                    Escalation.id == conflict_id,
                    Escalation.group_id == group_id,
                    Escalation.kind == "conflict",
                )
                .with_for_update()
            )
        ).scalar_one_or_none()

    if conflict is None:
        raise ConflictNotFoundError("conflict not found in this group")
    if conflict.status != "open":
        if (
            idempotency_key is not None
            and conflict.status == "closed"
            and conflict.closed_reason == "resolved"
            and isinstance(conflict.resolution, dict)
            and conflict.resolution.get("idempotency_key") == idempotency_key
        ):
            stored_suggestion = conflict.resolution.get("clarification_suggestion")
            if isinstance(stored_suggestion, str) and stored_suggestion.strip():
                replay_suggestion = stored_suggestion
            else:
                res_action = conflict.resolution.get("action")
                if res_action == "choose_item":
                    raw_winner = conflict.resolution.get("winning_item_id")
                    winner_item = (
                        items_by_id.get(raw_winner) if isinstance(raw_winner, int) else None
                    )
                    replay_suggestion = build_clarification_suggestion(
                        topic=conflict.topic,
                        action="choose_item",
                        winning_statement=winner_item.statement if winner_item is not None else "",
                    )
                else:
                    details = conflict.conflict_details or {}
                    replay_suggestion = build_clarification_suggestion(
                        topic=conflict.topic,
                        action="confirm_core",
                        core_field=details.get("core_field"),
                        core_value=details.get("core_value"),
                    )
            raw_related = conflict.resolution.get("closed_related_conflict_ids")
            replay_related = (
                [x for x in raw_related if isinstance(x, int)]
                if isinstance(raw_related, list)
                else []
            )
            return ResolvedConflictResult(
                conflict=conflict,
                clarification_suggestion=replay_suggestion,
                closed_related_conflict_ids=replay_related,
            )
        raise ConflictAlreadyClosedError("conflict is already closed")

    superseded_item_ids: list[int] = []
    removed_item_ids: list[int] = []
    unchanged_foreign_item_ids: list[int] = []

    if action == "choose_item":
        if is_core_conflict(conflict):
            raise ConflictResolutionError("core_conflict_requires_confirm_core")
        if winning_item_id is None or winning_item_id not in referenced_ids:
            raise ConflictResolutionError("invalid_winning_item")
        winner = items_by_id.get(winning_item_id)
        if winner is None or winner.org_id != org_id:
            raise ConflictResolutionError("invalid_winning_item")
        if winner.superseded_by is not None or winner.removed_at is not None:
            raise ConflictResolutionError("winning_item_inactive")

        for other_id in referenced_ids:
            if other_id == winner.id:
                continue
            other = items_by_id.get(other_id)
            if other is None:
                continue
            is_active = other.superseded_by is None and other.removed_at is None
            if other.group_id != group_id:
                # Strict cross-group ownership: never mutate sibling groups' knowledge_items.
                if is_active:
                    unchanged_foreign_item_ids.append(other.id)
                continue
            if not is_active:
                continue
            if winner.group_id == group_id:
                other.superseded_by = winner.id
                superseded_item_ids.append(other.id)
            else:
                # Winner lives in a sibling group: soft-remove local loser instead of setting
                # a cross-group superseded_by FK that ON DELETE SET NULL could resurrect.
                other.removed_at = now
                other.removed_by = actor_id
                removed_item_ids.append(other.id)

        resolution: dict[str, Any] = {
            "action": "choose_item",
            "winning_item_id": winner.id,
            "superseded_item_ids": superseded_item_ids,
            "removed_item_ids": removed_item_ids,
            "unchanged_foreign_item_ids": unchanged_foreign_item_ids,
        }
        suggestion = build_clarification_suggestion(
            topic=conflict.topic,
            action="choose_item",
            winning_statement=winner.statement,
        )
    else:
        if not is_core_conflict(conflict):
            raise ConflictResolutionError("not_a_core_conflict")
        for iid in referenced_ids:
            item = items_by_id.get(iid)
            if item is None:
                continue
            is_active = item.superseded_by is None and item.removed_at is None
            if item.group_id != group_id:
                if is_active:
                    unchanged_foreign_item_ids.append(item.id)
                continue
            if is_active:
                item.removed_at = now
                item.removed_by = actor_id
                removed_item_ids.append(item.id)

        details = conflict.conflict_details or {}
        resolution = {
            "action": "confirm_core",
            "removed_item_ids": removed_item_ids,
            "unchanged_foreign_item_ids": unchanged_foreign_item_ids,
        }
        suggestion = build_clarification_suggestion(
            topic=conflict.topic,
            action="confirm_core",
            core_field=details.get("core_field"),
            core_value=details.get("core_value"),
        )

    if idempotency_key is not None:
        resolution["idempotency_key"] = idempotency_key

    conflict.status = "closed"
    conflict.closed_reason = "resolved"
    conflict.closed_at = now
    conflict.closed_by = actor_id
    conflict.resolution = resolution
    await session.flush()

    inactivated_local_ids = [*superseded_item_ids, *removed_item_ids]
    closed_related_ids: list[int] = []
    if inactivated_local_ids:
        closed_related_ids = await _close_conflicts_for_removed_items(
            session,
            org_id=org_id,
            removed_item_ids=inactivated_local_ids,
            reason="item_removed",
            now=now,
            closed_by=actor_id,
            exclude_conflict_ids=(conflict.id,),
        )

    # When an idempotency_key is supplied, persist clarification_suggestion and
    # closed_related_conflict_ids inside resolution for exact idempotent replay
    # while keeping keyless V1 Leader Panel resolution payloads unchanged.
    if idempotency_key is not None:
        conflict.resolution = {
            **resolution,
            "clarification_suggestion": suggestion,
            "closed_related_conflict_ids": closed_related_ids,
        }
        await session.flush()

    return ResolvedConflictResult(
        conflict=conflict,
        clarification_suggestion=suggestion,
        closed_related_conflict_ids=closed_related_ids,
    )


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
    for_update: bool = False,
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
    if for_update:
        stmt = stmt.with_for_update(of=Escalation)
    return list((await session.execute(stmt)).scalars().all())
