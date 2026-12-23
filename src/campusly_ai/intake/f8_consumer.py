"""Primary intake transport: concurrent Messaging Schema v6 (F8) durable consumer."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from campusly_ai.core.client import CorePermissionDenied, CoreUnavailable
from campusly_ai.db.models import Group, PersonalDm, ProcessedEvent
from campusly_ai.deps import Deps
from campusly_ai.intake.handler import (
    handle_group_removed,
    handle_personal_dm_redaction,
    handle_personal_dm_removed,
    handle_redaction,
    ingest_messages,
    ingest_personal_dm_messages,
)
from campusly_ai.intake.poller import poll_group_detailed, poll_personal_dm_detailed
from campusly_ai.messaging.client import (
    MessagingClient,
    MessagingCursorExpired,
    MessagingLeaseLost,
    MessagingRetryable,
    MessagingUnavailable,
)
from campusly_ai.messaging.models import (
    ALL_EVENT_TYPES,
    EVENT_CONVERSATION_DELETED,
    EVENT_MEMBER_ADDED,
    EVENT_MEMBER_REMOVED,
    EVENT_MESSAGE_CREATED,
    EVENT_MESSAGE_REDACTED,
    AckItem,
    LeasedDelivery,
    Subscription,
)
from campusly_ai.metrics import METRICS

logger = logging.getLogger(__name__)

_PERMISSION_DENIED_BACKOFF_SECONDS = 30


def _log_agent_label(agent_sub: str) -> str:
    """Redact user_id embedded in `pa-<user_id>` agent principals before logging."""
    return "personal_dm" if agent_sub.startswith("pa-") else agent_sub


class F8Consumer:
    """Durable Schema v6 member-scoped consumer across group and Personal DM `agent_sub`s."""

    def __init__(self) -> None:
        self._subscription_ids: dict[str, UUID] = {}
        self._permission_denied_until: dict[str, datetime] = {}

    def _record_permission_denied(self, agent_sub: str, deps: Deps, *, now: datetime) -> None:
        deps.tokens.invalidate(agent_sub)
        self._subscription_ids.pop(agent_sub, None)
        self._permission_denied_until[agent_sub] = now + timedelta(
            seconds=_PERMISSION_DENIED_BACKOFF_SECONDS
        )
        logger.info("agent_permission_denied")

    async def ensure_subscription(self, agent_sub: str, deps: Deps) -> Subscription:
        """Create or idempotently fetch the single member-scoped subscription for `agent_sub`."""
        client = deps.messaging_for_agent(agent_sub)
        sub, _ = await client.create_subscription(
            name="default",
            scope_kind="member",
            event_types=list(ALL_EVENT_TYPES),
            start_mode=deps.settings.f8_start_mode,
            max_attempts=deps.settings.max_attempts,
            default_visibility_ms=deps.settings.f8_visibility_ms,
        )
        self._subscription_ids[agent_sub] = sub.id
        return sub

    async def _set_needs_resync(
        self,
        deps: Deps,
        group_ids: Sequence[str],
        dm_user_ids: Sequence[str] = (),
        *,
        value: bool,
    ) -> None:
        if not group_ids and not dm_user_ids:
            return
        async with deps.session_factory() as session:
            async with session.begin():
                if group_ids:
                    await session.execute(
                        update(Group)
                        .where(Group.id.in_(list(group_ids)))
                        .values(needs_resync=value)
                    )
                if dm_user_ids:
                    await session.execute(
                        update(PersonalDm)
                        .where(PersonalDm.user_id.in_(list(dm_user_ids)))
                        .values(needs_resync=value)
                    )

    async def _drain_needs_resync(
        self, agent_sub: str, deps: Deps, *, now: datetime
    ) -> tuple[int, bool]:
        """Finish pending post-410 history catch-up for both groups and personal DMs."""
        async with deps.session_factory() as session:
            pending_gids = list(
                (
                    await session.execute(
                        select(Group.id).where(
                            Group.agent_sub == agent_sub,
                            Group.needs_resync.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )
            pending_dms = list(
                (
                    await session.execute(
                        select(PersonalDm.user_id).where(
                            PersonalDm.agent_sub == agent_sub,
                            PersonalDm.needs_resync.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )
        if not pending_gids and not pending_dms:
            return 0, True

        total = 0
        all_caught_up = True
        max_age = deps.settings.resync_question_max_age_seconds
        for gid in pending_gids:
            outcome = await poll_group_detailed(
                gid,
                deps,
                now=now,
                strict=False,
                max_question_age_seconds=max_age,
                reconcile_deleted=True,
                scan_redactions=True,
            )
            total += outcome.processed
            if outcome.caught_up:
                if not outcome.removed:
                    await self._set_needs_resync(deps, [gid], [], value=False)
            else:
                all_caught_up = False

        for uid in pending_dms:
            try:
                outcome = await poll_personal_dm_detailed(
                    uid,
                    deps,
                    now=now,
                    strict=False,
                    max_age_seconds=max_age,
                    reconcile_deleted=True,
                    scan_redactions=True,
                )
            except CorePermissionDenied:
                self._record_permission_denied(agent_sub, deps, now=now)
                return total, False
            total += outcome.processed
            if outcome.caught_up:
                if not outcome.removed:
                    await self._set_needs_resync(deps, [], [uid], value=False)
            else:
                all_caught_up = False

        return total, all_caught_up

    async def _resync_and_reset(
        self,
        agent_sub: str,
        sub_id: UUID,
        client: MessagingClient,
        deps: Deps,
        *,
        now: datetime,
    ) -> int:
        """Fail-closed 410 cursor_expired recovery with zero tail gap across groups & personal DMs.

        1. Inspect subscription and persist `needs_resync=True` for all groups & DMs of `agent_sub`.
        2. Strict pre-reset history resync (including ghost pruning and missed redaction scan).
           If Core or Messaging transiently fails here, ABORT BEFORE calling `reset_subscription`.
        3. Explicitly `POST /v1/subscriptions/{sub_id}/reset` with `start_mode="head"`.
        4. Run post-reset catch-up to close any `(poll_1, reset(head)]` race window; clear
           `needs_resync=False` ONLY for groups/DMs that caught up cleanly.
        """
        logger.warning("cursor_expired agent=%s", _log_agent_label(agent_sub))
        METRICS.inc("campusly_ai_f8_cursor_expired_total")
        try:
            _ = await client.get_subscription(sub_id)
        except CorePermissionDenied:
            self._record_permission_denied(agent_sub, deps, now=now)
            return 0
        async with deps.session_factory() as session:
            group_ids = list(
                (await session.execute(select(Group.id).where(Group.agent_sub == agent_sub)))
                .scalars()
                .all()
            )
            dm_user_ids = list(
                (
                    await session.execute(
                        select(PersonalDm.user_id).where(PersonalDm.agent_sub == agent_sub)
                    )
                )
                .scalars()
                .all()
            )

        await self._set_needs_resync(deps, group_ids, dm_user_ids, value=True)

        max_age = deps.settings.resync_question_max_age_seconds
        resynced = 0
        surviving_gids: list[str] = []
        surviving_dms: list[str] = []
        try:
            for gid in group_ids:
                outcome = await poll_group_detailed(
                    gid,
                    deps,
                    now=now,
                    strict=True,
                    max_question_age_seconds=max_age,
                    reconcile_deleted=True,
                    scan_redactions=True,
                )
                resynced += outcome.processed
                if not outcome.caught_up:
                    logger.warning(
                        "cursor_expired_resync_incomplete agent=%s", _log_agent_label(agent_sub)
                    )
                    return resynced
                if not outcome.removed:
                    surviving_gids.append(gid)
            for uid in dm_user_ids:
                outcome = await poll_personal_dm_detailed(
                    uid,
                    deps,
                    now=now,
                    strict=True,
                    max_age_seconds=max_age,
                    reconcile_deleted=True,
                    scan_redactions=True,
                )
                resynced += outcome.processed
                if not outcome.caught_up:
                    logger.warning(
                        "cursor_expired_resync_incomplete agent=%s", _log_agent_label(agent_sub)
                    )
                    return resynced
                if not outcome.removed:
                    surviving_dms.append(uid)
        except CorePermissionDenied:
            self._record_permission_denied(agent_sub, deps, now=now)
            return resynced
        except (CoreUnavailable, MessagingRetryable):
            logger.warning("cursor_expired_resync_deferred agent=%s", _log_agent_label(agent_sub))
            return resynced

        try:
            await client.reset_subscription(sub_id, start_mode="head")
        except CorePermissionDenied:
            self._record_permission_denied(agent_sub, deps, now=now)
            return resynced

        # Post-reset catch-up closes BOTH (poll_1, reset(head)] message and redaction windows.
        for gid in surviving_gids:
            catchup = await poll_group_detailed(
                gid,
                deps,
                now=now,
                strict=False,
                max_question_age_seconds=max_age,
                reconcile_deleted=True,
                scan_redactions=True,
            )
            resynced += catchup.processed
            if catchup.caught_up and not catchup.removed:
                await self._set_needs_resync(deps, [gid], [], value=False)

        for uid in surviving_dms:
            catchup = await poll_personal_dm_detailed(
                uid,
                deps,
                now=now,
                strict=False,
                max_age_seconds=max_age,
                reconcile_deleted=True,
                scan_redactions=True,
            )
            resynced += catchup.processed
            if catchup.caught_up and not catchup.removed:
                await self._set_needs_resync(deps, [], [uid], value=False)

        return resynced

    async def _record_event_once(
        self,
        deps: Deps,
        *,
        subscription_id: UUID,
        event_id: UUID,
        event_type: str,
        now: datetime,
    ) -> bool:
        """Insert (subscription_id, event_id) into processed_events; False if already seen."""
        async with deps.session_factory() as session:
            async with session.begin():
                stmt = (
                    pg_insert(ProcessedEvent)
                    .values(
                        subscription_id=subscription_id,
                        event_id=event_id,
                        event_type=event_type,
                        processed_at=now,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[
                            ProcessedEvent.subscription_id,
                            ProcessedEvent.event_id,
                        ]
                    )
                    .returning(ProcessedEvent.event_id)
                )
                inserted = (await session.execute(stmt)).scalar_one_or_none()
        return inserted is not None

    async def _lookup_target_by_conversation(
        self,
        deps: Deps,
        *,
        conversation_id: UUID,
        agent_sub: str,
    ) -> tuple[Group | None, PersonalDm | None]:
        """Resolve either Group or PersonalDm strictly from trusted conversation_id + agent_sub."""
        async with deps.session_factory() as session:
            group = (
                await session.execute(
                    select(Group).where(
                        Group.conversation_id == conversation_id,
                        Group.agent_sub == agent_sub,
                    )
                )
            ).scalar_one_or_none()
            if group is not None:
                return group, None
            dm = (
                await session.execute(
                    select(PersonalDm).where(
                        PersonalDm.conversation_id == conversation_id,
                        PersonalDm.agent_sub == agent_sub,
                    )
                )
            ).scalar_one_or_none()
            return None, dm

    async def _process_delivery(
        self,
        agent_sub: str,
        sub_id: UUID,
        delivery: LeasedDelivery,
        deps: Deps,
        *,
        now: datetime,
    ) -> bool:
        """Process one leased delivery; returns True when ready to ack, False to nack/retry."""
        async with deps.session_factory() as session:
            already = (
                await session.execute(
                    select(ProcessedEvent.event_id).where(
                        ProcessedEvent.subscription_id == sub_id,
                        ProcessedEvent.event_id == delivery.event_id,
                    )
                )
            ).scalar_one_or_none()
        if already is not None:
            return True

        etype = delivery.event_type
        agent_principal = f"agent:{agent_sub}"

        if etype not in ALL_EVENT_TYPES:
            await self._record_event_once(
                deps,
                subscription_id=sub_id,
                event_id=delivery.event_id,
                event_type=etype,
                now=now,
            )
            return True

        group, dm = await self._lookup_target_by_conversation(
            deps,
            conversation_id=delivery.conversation_id,
            agent_sub=agent_sub,
        )
        if group is None and dm is None:
            await self._record_event_once(
                deps,
                subscription_id=sub_id,
                event_id=delivery.event_id,
                event_type=etype,
                now=now,
            )
            return True

        if group is not None:
            if group.needs_resync:
                return False

            if etype == EVENT_MESSAGE_CREATED:
                if delivery.message is not None:
                    if delivery.message.is_redacted:
                        await handle_redaction(group.id, delivery.message.id, deps, now=now)
                    else:
                        try:
                            await ingest_messages(
                                group.id,
                                [delivery.message],
                                deps,
                                now=now,
                                advance_cursor=True,
                            )
                        except CoreUnavailable:
                            logger.warning("core_unavailable group_id=%s", group.id)
                            return False
            elif etype == EVENT_MESSAGE_REDACTED:
                if delivery.message is not None:
                    await handle_redaction(group.id, delivery.message.id, deps, now=now)
            elif etype == EVENT_MEMBER_ADDED:
                if delivery.target_principal == agent_principal:
                    async with deps.session_factory() as session:
                        async with session.begin():
                            row = (
                                await session.execute(
                                    select(Group).where(Group.id == group.id).with_for_update()
                                )
                            ).scalar_one_or_none()
                            if row is not None and delivery.seq > row.agent_joined_seq:
                                row.agent_joined_seq = delivery.seq
                                if row.cursor_seq < delivery.seq:
                                    row.cursor_seq = delivery.seq
            elif etype == EVENT_MEMBER_REMOVED:
                if delivery.target_principal == agent_principal:
                    await handle_group_removed(group.id, deps)
            elif etype == EVENT_CONVERSATION_DELETED:
                await handle_group_removed(group.id, deps)
        elif dm is not None:
            if dm.needs_resync:
                return False

            if etype == EVENT_MESSAGE_CREATED:
                if delivery.message is not None:
                    if delivery.message.is_redacted:
                        await handle_personal_dm_redaction(
                            dm.user_id, delivery.message.id, deps, now=now
                        )
                    else:
                        await ingest_personal_dm_messages(
                            dm.user_id,
                            [delivery.message],
                            deps,
                            now=now,
                            advance_cursor=True,
                        )
            elif etype == EVENT_MESSAGE_REDACTED:
                if delivery.message is not None:
                    await handle_personal_dm_redaction(
                        dm.user_id, delivery.message.id, deps, now=now
                    )
            elif etype == EVENT_MEMBER_ADDED:
                if delivery.target_principal == agent_principal:
                    async with deps.session_factory() as session:
                        async with session.begin():
                            dm_row = (
                                await session.execute(
                                    select(PersonalDm)
                                    .where(PersonalDm.user_id == dm.user_id)
                                    .with_for_update()
                                )
                            ).scalar_one_or_none()
                            if dm_row is not None and delivery.seq > dm_row.agent_joined_seq:
                                dm_row.agent_joined_seq = delivery.seq
                                if dm_row.cursor_seq < delivery.seq:
                                    dm_row.cursor_seq = delivery.seq
                                dm_row.updated_at = now
            elif etype == EVENT_MEMBER_REMOVED:
                if delivery.target_principal == agent_principal:
                    await handle_personal_dm_removed(dm.user_id, deps, now=now)
            elif etype == EVENT_CONVERSATION_DELETED:
                await handle_personal_dm_removed(dm.user_id, deps, now=now)

        await self._record_event_once(
            deps,
            subscription_id=sub_id,
            event_id=delivery.event_id,
            event_type=etype,
            now=now,
        )
        return True

    async def consume_agent(self, agent_sub: str, deps: Deps, *, now: datetime) -> int:
        """Drain ready deliveries for one `agent_sub` (group or personal DM) in FIFO rounds."""
        denied_until = self._permission_denied_until.get(agent_sub)
        if denied_until is not None:
            if now < denied_until:
                return 0
            self._permission_denied_until.pop(agent_sub, None)

        client = deps.messaging_for_agent(agent_sub)
        sub_id = self._subscription_ids.get(agent_sub)
        if sub_id is None:
            try:
                sub = await self.ensure_subscription(agent_sub, deps)
                sub_id = sub.id
            except CorePermissionDenied:
                self._record_permission_denied(agent_sub, deps, now=now)
                return 0
            except (CoreUnavailable, MessagingRetryable):
                logger.warning(
                    "messaging_or_core_unavailable agent=%s", _log_agent_label(agent_sub)
                )
                return 0

        total_handled, all_caught_up = await self._drain_needs_resync(agent_sub, deps, now=now)
        if not all_caught_up:
            return total_handled

        for _ in range(20):
            try:
                leased = await client.lease(
                    sub_id,
                    limit=deps.settings.f8_lease_limit,
                    visibility_ms=deps.settings.f8_visibility_ms,
                )
            except CorePermissionDenied:
                self._record_permission_denied(agent_sub, deps, now=now)
                return total_handled
            except MessagingCursorExpired:
                return total_handled + await self._resync_and_reset(
                    agent_sub, sub_id, client, deps, now=now
                )
            except MessagingUnavailable:
                self._subscription_ids.pop(agent_sub, None)
                return total_handled
            except (CoreUnavailable, MessagingRetryable):
                logger.warning(
                    "messaging_or_core_unavailable agent=%s", _log_agent_label(agent_sub)
                )
                return total_handled

            if not leased.deliveries:
                return total_handled

            ack_items: list[AckItem] = []
            failed_conversations: set[UUID] = set()
            for delivery in leased.deliveries:
                if delivery.conversation_id in failed_conversations:
                    ok = False
                else:
                    ok = await self._process_delivery(agent_sub, sub_id, delivery, deps, now=now)
                if ok:
                    ack_items.append(
                        AckItem(event_id=delivery.event_id, lease_token=delivery.lease_token)
                    )
                    total_handled += 1
                else:
                    failed_conversations.add(delivery.conversation_id)
                    try:
                        await client.nack(
                            sub_id,
                            event_id=delivery.event_id,
                            lease_token=delivery.lease_token,
                            action="retry",
                            retry_after_ms=2000,
                            error_code="core_unavailable",
                        )
                    except (
                        CorePermissionDenied,
                        MessagingLeaseLost,
                        MessagingRetryable,
                        MessagingUnavailable,
                    ):
                        logger.warning("lease_lost agent=%s", _log_agent_label(agent_sub))

            if not ack_items:
                return total_handled

            try:
                await client.ack(sub_id, ack_items)
            except CorePermissionDenied:
                self._record_permission_denied(agent_sub, deps, now=now)
                return total_handled
            except (CoreUnavailable, MessagingRetryable, MessagingUnavailable):
                logger.warning("messaging_unavailable agent=%s", _log_agent_label(agent_sub))
                return total_handled

        return total_handled

    async def consume_all(self, deps: Deps, *, now: datetime) -> int:
        """Consume one F8 cycle concurrently across all group and Personal DM `agent_sub`s."""
        async with deps.session_factory() as session:
            group_subs = list(
                (await session.execute(select(Group.agent_sub).distinct())).scalars().all()
            )
            dm_subs = list(
                (await session.execute(select(PersonalDm.agent_sub).distinct())).scalars().all()
            )

        agent_subs = list(dict.fromkeys([*group_subs, *dm_subs]))
        if not agent_subs:
            return 0

        semaphore = asyncio.Semaphore(deps.settings.f8_max_concurrency)

        async def _run_one(agent_sub: str) -> int:
            async with semaphore:
                return await self.consume_agent(agent_sub, deps, now=now)

        results = await asyncio.gather(
            *(_run_one(sub) for sub in agent_subs), return_exceptions=True
        )
        total = 0
        for agent_sub, res in zip(agent_subs, results, strict=True):
            if isinstance(res, BaseException):
                logger.exception(
                    "f8_consume_agent_error agent=%s", _log_agent_label(agent_sub), exc_info=res
                )
            else:
                total += res
        return total
