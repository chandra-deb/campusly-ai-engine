"""Primary intake transport: Messaging Schema v6 (F8) durable consumer per `agent_sub`."""

from __future__ import annotations

import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from campusly_ai.core.client import CoreUnavailable
from campusly_ai.db.models import Group, ProcessedEvent
from campusly_ai.deps import Deps
from campusly_ai.intake.handler import (
    handle_group_removed,
    handle_redaction,
    ingest_messages,
)
from campusly_ai.intake.poller import poll_group_detailed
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


class F8Consumer:
    """Durable Schema v6 member-scoped consumer keyed by multi-room `agent_sub`."""

    def __init__(self) -> None:
        self._subscription_ids: dict[str, UUID] = {}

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

    async def _set_needs_resync(self, deps: Deps, group_ids: list[str], *, value: bool) -> None:
        if not group_ids:
            return
        async with deps.session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(Group).where(Group.id.in_(group_ids)).values(needs_resync=value)
                )

    async def _drain_needs_resync(
        self, agent_sub: str, deps: Deps, *, now: datetime
    ) -> tuple[int, bool]:
        """Finish pending post-410 history catch-up; returns `(processed, all_caught_up)`."""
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
        if not pending_gids:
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
                    await self._set_needs_resync(deps, [gid], value=False)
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
        """Fail-closed 410 cursor_expired recovery with zero tail gap:

        1. Inspect subscription and persist `needs_resync=True` for all groups of `agent_sub`.
        2. Strict pre-reset history resync (including ghost-group pruning and missed pre-outage
           redaction scan). If Core or Messaging transiently fails here, ABORT BEFORE calling
           `reset_subscription` so Messaging keeps returning 410 until resync succeeds.
        3. Explicitly `POST /v1/subscriptions/{sub_id}/reset` with `start_mode="head"`.
        4. Run a post-reset catch-up pass to close any `(poll_1, reset(head)]` race window;
           clear `needs_resync=False` ONLY for groups that caught up cleanly.
        """
        logger.warning("cursor_expired agent_sub=%s", agent_sub)
        METRICS.inc("campusly_ai_f8_cursor_expired_total")
        _ = await client.get_subscription(sub_id)
        async with deps.session_factory() as session:
            group_ids = list(
                (await session.execute(select(Group.id).where(Group.agent_sub == agent_sub)))
                .scalars()
                .all()
            )

        await self._set_needs_resync(deps, group_ids, value=True)

        max_age = deps.settings.resync_question_max_age_seconds
        resynced = 0
        surviving_gids: list[str] = []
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
                if not outcome.removed:
                    surviving_gids.append(gid)
        except (CoreUnavailable, MessagingRetryable):
            logger.warning("cursor_expired_resync_deferred agent_sub=%s", agent_sub)
            return resynced

        await client.reset_subscription(sub_id, start_mode="head")

        # Post-reset catch-up closes BOTH the (poll_1, reset(head)] message AND redaction windows.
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
                await self._set_needs_resync(deps, [gid], value=False)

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

    async def _lookup_group_by_conversation(
        self,
        deps: Deps,
        *,
        conversation_id: UUID,
        agent_sub: str,
    ) -> Group | None:
        """Resolve group strictly from trusted conversation_id + agent_sub."""
        async with deps.session_factory() as session:
            group = (
                await session.execute(
                    select(Group).where(
                        Group.conversation_id == conversation_id,
                        Group.agent_sub == agent_sub,
                    )
                )
            ).scalar_one_or_none()
        return group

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
        # Check already processed before touching Core/handlers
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
            # Schema v6 forward-compatibility: ignore unknown event_type and ack cleanly.
            await self._record_event_once(
                deps,
                subscription_id=sub_id,
                event_id=delivery.event_id,
                event_type=etype,
                now=now,
            )
            return True

        group = await self._lookup_group_by_conversation(
            deps,
            conversation_id=delivery.conversation_id,
            agent_sub=agent_sub,
        )
        if group is None:
            # Unregistered conversation for this agent: record and ack so it doesn't stall FIFO.
            await self._record_event_once(
                deps,
                subscription_id=sub_id,
                event_id=delivery.event_id,
                event_type=etype,
                now=now,
            )
            return True

        if group.needs_resync:
            # Never advance cursor_seq past an unfinished history resync gap!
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

        await self._record_event_once(
            deps,
            subscription_id=sub_id,
            event_id=delivery.event_id,
            event_type=etype,
            now=now,
        )
        return True

    async def consume_agent(self, agent_sub: str, deps: Deps, *, now: datetime) -> int:
        """Drain ready deliveries for one multi-room `agent_sub` in bounded FIFO rounds."""
        client = deps.messaging_for_agent(agent_sub)
        sub_id = self._subscription_ids.get(agent_sub)
        if sub_id is None:
            try:
                sub = await self.ensure_subscription(agent_sub, deps)
                sub_id = sub.id
            except (CoreUnavailable, MessagingRetryable):
                logger.warning("messaging_or_core_unavailable agent_sub=%s", agent_sub)
                return 0

        total_handled, all_caught_up = await self._drain_needs_resync(agent_sub, deps, now=now)
        if not all_caught_up:
            # Hold leasing new F8 events until pending post-410 history catch-up completes.
            return total_handled
        for _ in range(20):
            try:
                leased = await client.lease(
                    sub_id,
                    limit=deps.settings.f8_lease_limit,
                    visibility_ms=deps.settings.f8_visibility_ms,
                )
            except MessagingCursorExpired:
                return total_handled + await self._resync_and_reset(
                    agent_sub, sub_id, client, deps, now=now
                )
            except MessagingUnavailable:
                # Subscription was deleted externally; clear cache to recreate on next tick.
                self._subscription_ids.pop(agent_sub, None)
                return total_handled
            except (CoreUnavailable, MessagingRetryable):
                # Never auto-retry an uncertain lease call.
                logger.warning("messaging_or_core_unavailable agent_sub=%s", agent_sub)
                return total_handled

            if not leased.deliveries:
                return total_handled

            ack_items: list[AckItem] = []
            failed_conversations: set[UUID] = set()
            for delivery in leased.deliveries:
                if delivery.conversation_id in failed_conversations:
                    # Preserve per-conversation cursor_seq contiguity when an earlier event nacked.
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
                    except (MessagingLeaseLost, MessagingRetryable, MessagingUnavailable):
                        logger.warning("lease_lost agent_sub=%s", agent_sub)

            if not ack_items:
                return total_handled

            try:
                await client.ack(sub_id, ack_items)
            except (CoreUnavailable, MessagingRetryable, MessagingUnavailable):
                logger.warning("messaging_unavailable agent_sub=%s", agent_sub)
                return total_handled

        return total_handled

    async def consume_all(self, deps: Deps, *, now: datetime) -> int:
        """Consume one F8 cycle for every distinct `agent_sub` registered in `groups`."""
        async with deps.session_factory() as session:
            agent_subs = list(
                (await session.execute(select(Group.agent_sub).distinct())).scalars().all()
            )
        total = 0
        for agent_sub in agent_subs:
            total += await self.consume_agent(agent_sub, deps, now=now)
        return total
