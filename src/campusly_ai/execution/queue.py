"""PostgreSQL-backed leased and fenced run queue with smart per-sender and per-DM coalescing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.db.models import Group, PersonalDm, Run
from campusly_ai.messaging.models import ChatMessage

RunKind = Literal[
    "question",
    "leader_statement",
    "activity_recheck",
    "personal_dm_turn",
    "personal_dm_confirmation",
    "personal_dm_inbound_card",
    "personal_dm_notification",
]


class ResyncInProgressError(Exception):
    """Base error raised when a run cannot execute safely during F8 history resync."""


class GroupResyncInProgressError(ResyncInProgressError):
    """Raised when a run cannot execute safely while its group is undergoing F8 history resync."""

    def __init__(self, group_id: str) -> None:
        super().__init__(f"group {group_id} is resyncing")
        self.group_id = group_id


class PersonalDmResyncInProgressError(ResyncInProgressError):
    """Raised when a personal DM turn cannot execute safely during F8 history resync."""

    def __init__(self, user_id: str) -> None:
        super().__init__(f"personal_dm {user_id} is resyncing")
        self.user_id = user_id


@dataclass(frozen=True)
class Lease:
    """Fenced execution lease for one claimed run."""

    run_id: int
    token: UUID
    group_id: str | None
    kind: RunKind
    messages: list[ChatMessage]
    maybe: bool
    attempts: int
    activity_id: int | None = None
    personal_dm_user_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


def _serialize_message(message: ChatMessage) -> dict[str, Any]:
    return message.model_dump(mode="json", exclude_none=True)


def _deserialize_messages(payload: dict[str, Any]) -> list[ChatMessage]:
    raw_messages = payload.get("messages", [])
    return [ChatMessage.model_validate(item) for item in raw_messages]


async def enqueue_question(
    session: AsyncSession,
    group_id: str,
    message: ChatMessage,
    *,
    maybe: bool,
    now: datetime,
    coalesce_seconds: float,
) -> int | None:
    """Enqueue or coalesce a student question run for (group_id, sender)."""
    not_before = now + timedelta(seconds=coalesce_seconds)
    msg_id_str = str(message.id)

    existing_stmt = (
        select(Run)
        .where(
            Run.group_id == group_id,
            Run.kind == "question",
            Run.status == "pending",
            Run.sender == message.sender,
        )
        .order_by(Run.id.desc())
        .limit(1)
        .with_for_update()
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        raw_messages = list(existing.payload.get("messages", []))
        if any(item.get("id") == msg_id_str for item in raw_messages):
            return None
        raw_messages.append(_serialize_message(message))
        existing.payload = {
            "messages": raw_messages,
            "maybe": bool(existing.payload.get("maybe", False)) and maybe,
        }
        existing.not_before = not_before
        existing.updated_at = now
        await session.flush()
        return existing.id

    dedupe_key = f"question:{message.id}"
    payload = {
        "messages": [_serialize_message(message)],
        "maybe": maybe,
    }
    insert_stmt = (
        pg_insert(Run)
        .values(
            group_id=group_id,
            personal_dm_user_id=None,
            kind="question",
            dedupe_key=dedupe_key,
            sender=message.sender,
            payload=payload,
            status="pending",
            not_before=not_before,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Run.dedupe_key])
        .returning(Run.id)
    )
    run_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    return int(run_id) if run_id is not None else None


async def enqueue_leader_statement(
    session: AsyncSession,
    group_id: str,
    message: ChatMessage,
    *,
    now: datetime,
) -> int | None:
    """Enqueue a leader-statement run, deduplicated by message id."""
    dedupe_key = f"leader_statement:{message.id}"
    payload = {
        "messages": [_serialize_message(message)],
        "maybe": False,
    }
    insert_stmt = (
        pg_insert(Run)
        .values(
            group_id=group_id,
            personal_dm_user_id=None,
            kind="leader_statement",
            dedupe_key=dedupe_key,
            sender=message.sender,
            payload=payload,
            status="pending",
            not_before=now,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Run.dedupe_key])
        .returning(Run.id)
    )
    run_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    return int(run_id) if run_id is not None else None


async def enqueue_activity_recheck(
    session: AsyncSession,
    group_id: str,
    activity_id: int,
    *,
    reason: str,
    activity_version: str | None,
    now: datetime,
    coalesce_seconds: float,
) -> int:
    """Enqueue or coalesce a pending activity conflict recheck for `(group_id, activity_id)`."""
    not_before = now + timedelta(seconds=coalesce_seconds)
    payload: dict[str, Any] = {
        "messages": [],
        "maybe": False,
        "activity_id": activity_id,
        "reason": reason,
        "activity_version": activity_version,
    }
    insert_stmt = pg_insert(Run).values(
        group_id=group_id,
        personal_dm_user_id=None,
        kind="activity_recheck",
        activity_id=activity_id,
        dedupe_key=f"activity_recheck:{group_id}:{activity_id}:{uuid4()}",
        sender="core",
        payload=payload,
        status="pending",
        not_before=not_before,
        attempts=0,
        created_at=now,
        updated_at=now,
    )
    upsert_stmt = insert_stmt.on_conflict_do_update(
        index_elements=[Run.group_id, Run.activity_id],
        index_where=text("kind = 'activity_recheck' AND status = 'pending'"),
        set_={
            "payload": insert_stmt.excluded.payload,
            "not_before": insert_stmt.excluded.not_before,
            "updated_at": now,
        },
    ).returning(Run.id)
    run_id = (await session.execute(upsert_stmt)).scalar_one()
    return int(run_id)


async def enqueue_personal_dm_turn(
    session: AsyncSession,
    user_id: str,
    message: ChatMessage,
    *,
    now: datetime,
    coalesce_seconds: float,
) -> int | None:
    """Enqueue or coalesce a Personal Assistant DM turn for `user_id`."""
    not_before = now + timedelta(seconds=coalesce_seconds)
    msg_id_str = str(message.id)

    existing_stmt = (
        select(Run)
        .where(
            Run.personal_dm_user_id == user_id,
            Run.kind == "personal_dm_turn",
            Run.status == "pending",
        )
        .order_by(Run.id.desc())
        .limit(1)
        .with_for_update()
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        raw_messages = list(existing.payload.get("messages", []))
        if any(item.get("id") == msg_id_str for item in raw_messages):
            return None
        raw_messages.append(_serialize_message(message))
        existing.payload = {"messages": raw_messages, "maybe": False}
        existing.not_before = not_before
        existing.updated_at = now
        await session.flush()
        return existing.id

    dedupe_key = f"personal_dm_turn:{message.id}"
    payload = {"messages": [_serialize_message(message)], "maybe": False}
    insert_stmt = (
        pg_insert(Run)
        .values(
            group_id=None,
            personal_dm_user_id=user_id,
            kind="personal_dm_turn",
            dedupe_key=dedupe_key,
            sender=message.sender,
            payload=payload,
            status="pending",
            not_before=not_before,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Run.dedupe_key])
        .returning(Run.id)
    )
    run_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    return int(run_id) if run_id is not None else None


async def enqueue_personal_dm_inbound_card(
    session: AsyncSession,
    user_id: str,
    *,
    proposal_id: UUID,
    revision: int,
    now: datetime,
) -> int | None:
    """Enqueue an idempotent inbound member-request Proposal Card for the Real President."""
    dedupe_key = f"dm_inbound_card:{proposal_id}:{revision}"
    payload: dict[str, Any] = {
        "messages": [],
        "maybe": False,
        "proposal_id": str(proposal_id),
        "revision": revision,
    }
    insert_stmt = (
        pg_insert(Run)
        .values(
            group_id=None,
            personal_dm_user_id=user_id,
            kind="personal_dm_inbound_card",
            dedupe_key=dedupe_key,
            sender="core",
            payload=payload,
            status="pending",
            not_before=now,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Run.dedupe_key])
        .returning(Run.id)
    )
    run_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    return int(run_id) if run_id is not None else None


async def enqueue_personal_dm_notification(
    session: AsyncSession,
    user_id: str,
    *,
    idempotency_key: str,
    headline: str,
    body: str,
    severity: Literal["info", "success", "warning", "error"],
    scheduled_action_id: str | None = None,
    activity_id: int | None = None,
    suggestions: Sequence[Mapping[str, str]] | None = None,
    now: datetime,
) -> int | None:
    """Enqueue an idempotent Core-originated DM notification run for `user_id`."""
    dedupe_key = f"dm_notify:{idempotency_key}"
    serialized_suggestions: list[dict[str, str]] = []
    for item in suggestions or ():
        label = str(item.get("label", "")).strip()
        message = str(item.get("message", "")).strip()
        if label and message:
            serialized_suggestions.append({"label": label[:80], "message": message[:240]})
        if len(serialized_suggestions) >= 4:
            break

    payload: dict[str, Any] = {
        "messages": [],
        "maybe": False,
        "idempotency_key": idempotency_key,
        "headline": headline,
        "body": body,
        "severity": severity,
        "scheduled_action_id": scheduled_action_id,
        "activity_id": activity_id,
        "suggestions": serialized_suggestions,
    }
    insert_stmt = (
        pg_insert(Run)
        .values(
            group_id=None,
            personal_dm_user_id=user_id,
            kind="personal_dm_notification",
            dedupe_key=dedupe_key,
            sender="core",
            payload=payload,
            status="pending",
            not_before=now,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Run.dedupe_key])
        .returning(Run.id)
    )
    run_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    return int(run_id) if run_id is not None else None


async def enqueue_personal_dm_confirmation(
    session: AsyncSession,
    user_id: str,
    *,
    proposal_id: UUID,
    revision: int,
    receipt_id: UUID | None,
    proposal_status: str,
    summary: str,
    activity_id: int | None = None,
    group_conversation_id: str | None = None,
    recipient_role: Literal["owner", "requester"] = "owner",
    source_proposal_id: str | None = None,
    suggestions: Sequence[str] | None = None,
    dedupe_key_override: str | None = None,
    headline_override: str | None = None,
    now: datetime,
) -> int | None:
    """Enqueue an idempotent DM confirmation reply after Core finalizes a proposal."""
    if dedupe_key_override is not None:
        dedupe_key = dedupe_key_override
    elif recipient_role == "requester":
        dedupe_key = f"dm_confirm:{proposal_id}:{revision}:{receipt_id}:requester:{user_id}"
    else:
        dedupe_key = f"dm_confirm:{proposal_id}:{revision}:{receipt_id}"

    payload: dict[str, Any] = {
        "messages": [],
        "maybe": False,
        "proposal_id": str(proposal_id),
        "revision": revision,
        "receipt_id": str(receipt_id) if receipt_id is not None else None,
        "proposal_status": proposal_status,
        "summary": summary,
        "activity_id": activity_id,
        "group_conversation_id": group_conversation_id,
        "recipient_role": recipient_role,
        "source_proposal_id": source_proposal_id,
    }
    if suggestions:
        payload["suggestions"] = [s.strip() for s in suggestions if s and s.strip()][:4]
    if headline_override is not None:
        payload["headline"] = headline_override

    insert_stmt = (
        pg_insert(Run)
        .values(
            group_id=None,
            personal_dm_user_id=user_id,
            kind="personal_dm_confirmation",
            dedupe_key=dedupe_key,
            sender="core",
            payload=payload,
            status="pending",
            not_before=now,
            attempts=0,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[Run.dedupe_key])
        .returning(Run.id)
    )
    run_id = (await session.execute(insert_stmt)).scalar_one_or_none()
    return int(run_id) if run_id is not None else None


async def cancel_pending_message(
    session: AsyncSession,
    group_id: str,
    message_id: UUID,
    *,
    now: datetime,
) -> bool:
    """Remove a recalled message from any pending run in this group."""
    target = str(message_id)
    stmt = select(Run).where(Run.group_id == group_id, Run.status == "pending").with_for_update()
    runs = (await session.execute(stmt)).scalars().all()
    changed = False
    for run in runs:
        raw_messages = list(run.payload.get("messages", []))
        remaining = [item for item in raw_messages if item.get("id") != target]
        if len(remaining) == len(raw_messages):
            continue
        changed = True
        if not remaining:
            run.status = "done"
            run.payload = {"messages": [], "maybe": False}
            run.updated_at = now
        else:
            run.payload = {
                "messages": remaining,
                "maybe": bool(run.payload.get("maybe", False)),
            }
            run.updated_at = now
    if changed:
        await session.flush()
    return changed


async def cancel_pending_personal_dm_message(
    session: AsyncSession,
    user_id: str,
    message_id: UUID,
    *,
    now: datetime,
) -> bool:
    """Remove a recalled message from any pending personal_dm_turn run for `user_id`."""
    target = str(message_id)
    stmt = (
        select(Run)
        .where(
            Run.personal_dm_user_id == user_id,
            Run.kind == "personal_dm_turn",
            Run.status == "pending",
        )
        .with_for_update()
    )
    runs = (await session.execute(stmt)).scalars().all()
    changed = False
    for run in runs:
        raw_messages = list(run.payload.get("messages", []))
        remaining = [item for item in raw_messages if item.get("id") != target]
        if len(remaining) == len(raw_messages):
            continue
        changed = True
        if not remaining:
            run.status = "done"
            run.payload = {"messages": [], "maybe": False}
            run.updated_at = now
        else:
            run.payload = {"messages": remaining, "maybe": False}
            run.updated_at = now
    if changed:
        await session.flush()
    return changed


async def cancel_pending_personal_dm_runs(
    session: AsyncSession,
    user_id: str,
    *,
    now: datetime,
) -> int:
    """Mark all pending Personal DM runs for `user_id` done (e.g. on DM deletion)."""
    stmt = (
        update(Run)
        .where(Run.personal_dm_user_id == user_id, Run.status == "pending")
        .values(status="done", last_error="dm_deleted", updated_at=now)
        .returning(Run.id)
    )
    return len((await session.execute(stmt)).all())


async def claim_next(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime,
    lease_seconds: int,
) -> Lease | None:
    """Atomically claim one eligible run, serializing per group_id and per personal_dm_user_id."""
    async with session_factory() as session:
        async with session.begin():
            busy_groups = (
                select(Run.group_id)
                .where(
                    Run.group_id.is_not(None),
                    Run.status == "running",
                    Run.leased_until.is_not(None),
                    Run.leased_until > now,
                )
                .scalar_subquery()
            )
            resyncing_groups = (
                select(Group.id).where(Group.needs_resync.is_(True)).scalar_subquery()
            )
            busy_personal_dms = (
                select(Run.personal_dm_user_id)
                .where(
                    Run.personal_dm_user_id.is_not(None),
                    Run.status == "running",
                    Run.leased_until.is_not(None),
                    Run.leased_until > now,
                )
                .scalar_subquery()
            )
            resyncing_personal_dms = (
                select(PersonalDm.user_id)
                .where(PersonalDm.needs_resync.is_(True))
                .scalar_subquery()
            )

            eligible = or_(
                and_(Run.status == "pending", Run.not_before <= now),
                and_(
                    Run.status == "running",
                    Run.leased_until.is_not(None),
                    Run.leased_until <= now,
                ),
            )
            group_ready = and_(
                Run.group_id.is_not(None),
                Run.group_id.not_in(busy_groups),
                Run.group_id.not_in(resyncing_groups),
            )
            dm_ready = and_(
                Run.personal_dm_user_id.is_not(None),
                Run.personal_dm_user_id.not_in(busy_personal_dms),
                or_(
                    Run.kind.in_(
                        (
                            "personal_dm_confirmation",
                            "personal_dm_inbound_card",
                            "personal_dm_notification",
                        )
                    ),
                    Run.personal_dm_user_id.not_in(resyncing_personal_dms),
                ),
            )

            stmt = (
                select(Run)
                .where(eligible, or_(group_ready, dm_ready))
                .order_by(Run.not_before.asc(), Run.id.asc())
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            run = (await session.execute(stmt)).scalar_one_or_none()
            if run is None:
                return None

            token = uuid4()
            run.status = "running"
            run.lease_token = token
            run.leased_until = now + timedelta(seconds=lease_seconds)
            run.attempts = run.attempts + 1
            run.updated_at = now
            await session.flush()

            kind: RunKind
            if run.kind == "question":
                kind = "question"
            elif run.kind == "activity_recheck":
                kind = "activity_recheck"
            elif run.kind == "personal_dm_turn":
                kind = "personal_dm_turn"
            elif run.kind == "personal_dm_confirmation":
                kind = "personal_dm_confirmation"
            elif run.kind == "personal_dm_inbound_card":
                kind = "personal_dm_inbound_card"
            elif run.kind == "personal_dm_notification":
                kind = "personal_dm_notification"
            else:
                kind = "leader_statement"

            return Lease(
                run_id=run.id,
                token=token,
                group_id=run.group_id,
                kind=kind,
                messages=_deserialize_messages(run.payload),
                maybe=bool(run.payload.get("maybe", False)),
                attempts=run.attempts,
                activity_id=run.activity_id,
                personal_dm_user_id=run.personal_dm_user_id,
                payload=dict(run.payload),
            )


async def complete(session: AsyncSession, lease: Lease, *, now: datetime | None = None) -> bool:
    """Mark a leased run done, fenced by (run_id, lease_token)."""
    ts = now or datetime.now().astimezone()
    stmt = (
        update(Run)
        .where(Run.id == lease.run_id, Run.lease_token == lease.token)
        .values(
            status="done",
            lease_token=None,
            leased_until=None,
            updated_at=ts,
        )
        .returning(Run.id)
    )
    updated_id = (await session.execute(stmt)).scalar_one_or_none()
    return updated_id is not None


async def fail(
    session: AsyncSession,
    lease: Lease,
    *,
    category: str,
    now: datetime,
    max_attempts: int,
) -> bool:
    """Fail or schedule a backoff retry for a leased run, fenced by (run_id, lease_token)."""
    if lease.attempts >= max_attempts:
        next_status = "failed"
        next_not_before = now
        error_note = category
    else:
        backoff_seconds = min(60, 2 * (2 ** max(0, lease.attempts - 1)))
        next_status = "pending"
        next_not_before = now + timedelta(seconds=backoff_seconds)
        error_note = category

    if (
        lease.kind == "activity_recheck"
        and next_status == "pending"
        and lease.activity_id is not None
        and lease.group_id is not None
    ):
        newer_pending = (
            await session.execute(
                select(Run.id)
                .where(
                    Run.group_id == lease.group_id,
                    Run.kind == "activity_recheck",
                    Run.activity_id == lease.activity_id,
                    Run.status == "pending",
                    Run.id != lease.run_id,
                )
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if newer_pending is not None:
            next_status = "done"
            next_not_before = now
            error_note = f"{category}:coalesced"

    stmt = (
        update(Run)
        .where(Run.id == lease.run_id, Run.lease_token == lease.token)
        .values(
            status=next_status,
            not_before=next_not_before,
            lease_token=None,
            leased_until=None,
            last_error=error_note,
            updated_at=now,
        )
        .returning(Run.id)
    )
    updated_id = (await session.execute(stmt)).scalar_one_or_none()
    return updated_id is not None


async def defer_for_resync(
    session: AsyncSession,
    lease: Lease,
    *,
    now: datetime,
    delay_seconds: int = 5,
) -> bool:
    """Release a leased run back to pending without burning retry attempts while resync runs."""
    next_status = "pending"
    next_not_before = now + timedelta(seconds=delay_seconds)
    error_note = "resync_in_progress"

    if (
        lease.kind == "activity_recheck"
        and lease.activity_id is not None
        and lease.group_id is not None
    ):
        newer_pending = (
            await session.execute(
                select(Run.id)
                .where(
                    Run.group_id == lease.group_id,
                    Run.kind == "activity_recheck",
                    Run.activity_id == lease.activity_id,
                    Run.status == "pending",
                    Run.id != lease.run_id,
                )
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if newer_pending is not None:
            next_status = "done"
            next_not_before = now
            error_note = "resync_in_progress:coalesced"

    stmt = (
        update(Run)
        .where(Run.id == lease.run_id, Run.lease_token == lease.token)
        .values(
            status=next_status,
            not_before=next_not_before,
            lease_token=None,
            leased_until=None,
            attempts=max(0, lease.attempts - 1),
            last_error=error_note,
            updated_at=now,
        )
        .returning(Run.id)
    )
    updated_id = (await session.execute(stmt)).scalar_one_or_none()
    return updated_id is not None
