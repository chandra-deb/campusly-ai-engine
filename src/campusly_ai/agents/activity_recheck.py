"""Worker handler for Core activity-edit conflict re-checks (`kind='activity_recheck'`)."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from campusly_ai.agents.context import (
    ActivityRecheckContext,
    EscalationView,
    KnowledgeView,
)
from campusly_ai.agents.copy import UNKNOWN_NAME
from campusly_ai.agents.decisions import ActivityRecheckConflict, ActivityRecheckDecision
from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import GroupResyncInProgressError, Lease
from campusly_ai.knowledge.store import is_core_conflict

logger = logging.getLogger(__name__)

_ACTIVITY_RECHECK_NS = uuid5(NAMESPACE_URL, "https://campusly.local/ai-engine/activity-recheck")


def _conflict_key(activity_id: int, item_ids: list[int]) -> str:
    canonical = f"{activity_id}:{','.join(str(i) for i in sorted(set(item_ids)))}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"recheck:{activity_id}:{digest}"


def _recheck_message_id(group_id: str, conflict_key: str, run_id: int) -> UUID:
    return uuid5(_ACTIVITY_RECHECK_NS, f"{group_id}:{conflict_key}:{run_id}")


def validate_activity_recheck(
    decision: ActivityRecheckDecision,
    ctx: ActivityRecheckContext,
) -> ActivityRecheckDecision:
    """Deterministically gate model output to valid local active items & open Core conflicts."""
    open_core_ids = {c.id for c in ctx.open_core_conflicts}
    local_active_ids = {k.id for k in ctx.knowledge}

    valid_resolved = list(
        dict.fromkeys(cid for cid in decision.resolved_conflict_ids if cid in open_core_ids)
    )

    valid_new: list[ActivityRecheckConflict] = []
    seen_item_sets: set[tuple[int, ...]] = set()
    for conf in decision.new_conflicts:
        clean_field = conf.core_field.strip()
        clean_value = conf.core_value.strip()
        clean_desc = conf.description.strip()
        if not clean_field or not clean_value or not clean_desc:
            continue
        valid_items = sorted({iid for iid in conf.item_ids if iid in local_active_ids})
        if not valid_items:
            continue
        key = tuple(valid_items)
        if key in seen_item_sets:
            continue
        seen_item_sets.add(key)
        valid_new.append(
            ActivityRecheckConflict(
                topic=conf.topic.strip()[:80] or "activity details",
                item_ids=valid_items,
                core_field=clean_field[:80],
                core_value=clean_value[:300],
                description=clean_desc[:400],
            )
        )

    return ActivityRecheckDecision(
        resolved_conflict_ids=valid_resolved,
        new_conflicts=valid_new,
    )


async def run_activity_recheck(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Re-check one group's local knowledge & open Core conflicts against an updated activity."""
    activity_id = lease.activity_id
    if activity_id is None or lease.group_id is None:
        return

    reason = str(lease.payload.get("reason") or "activity_updated")
    raw_version = lease.payload.get("activity_version")
    activity_version = str(raw_version) if raw_version is not None else None

    async with deps.session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == lease.group_id))
        ).scalar_one_or_none()
    if group is None or group.mode == "off":
        return
    if group.needs_resync:
        raise GroupResyncInProgressError(group.id)

    # Fetch live Core activity & group context outside any DB transaction.
    activity = await deps.core.public_activity(activity_id)
    if activity is None:
        # Absence / unpublished status is never evidence to auto-close or open Core conflicts.
        return
    if activity.org_id != group.org_id:
        return

    if not activity_version or not activity_version.strip():
        canonical_pub = json.dumps(activity.model_dump(mode="json"), sort_keys=True)
        activity_version = "pub-" + hashlib.sha256(canonical_pub.encode("utf-8")).hexdigest()[:16]
    else:
        activity_version = activity_version.strip()

    group_ctx = await deps.core.group_context(group.id)
    if group_ctx is None or group_ctx.org_id != group.org_id:
        return
    covers_activity = activity_id in group_ctx.activity_ids

    # Load local active knowledge relevant to this activity + open leader_vs_core conflicts.
    async with deps.session_factory() as session:
        current_needs_resync = (
            await session.execute(select(Group.needs_resync).where(Group.id == group.id))
        ).scalar_one_or_none()
        if current_needs_resync is None:
            return
        if current_needs_resync:
            raise GroupResyncInProgressError(group.id)

        if covers_activity:
            k_filter = or_(
                KnowledgeItem.activity_id == activity_id,
                KnowledgeItem.activity_id.is_(None),
            )
        else:
            k_filter = KnowledgeItem.activity_id == activity_id

        local_items = list(
            (
                await session.execute(
                    select(KnowledgeItem)
                    .where(
                        KnowledgeItem.group_id == group.id,
                        KnowledgeItem.org_id == group.org_id,
                        KnowledgeItem.superseded_by.is_(None),
                        KnowledgeItem.removed_at.is_(None),
                        k_filter,
                    )
                    .order_by(KnowledgeItem.id.asc())
                )
            )
            .scalars()
            .all()
        )
        open_conflicts_rows = list(
            (
                await session.execute(
                    select(Escalation)
                    .where(
                        Escalation.group_id == group.id,
                        Escalation.kind == "conflict",
                        Escalation.status == "open",
                        Escalation.activity_id == activity_id,
                    )
                    .order_by(Escalation.id.asc())
                )
            )
            .scalars()
            .all()
        )
    open_core_rows = [row for row in open_conflicts_rows if is_core_conflict(row)]

    # Nothing to check -> zero LLM call!
    if not local_items and not open_core_rows:
        return

    names = await deps.core.user_names([k.author_sub for k in local_items]) if local_items else {}
    for leader in group_ctx.leaders:
        names.setdefault(leader.sub, leader.name)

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
    open_core_views = [
        EscalationView(
            id=esc.id,
            kind=esc.kind,
            topic=esc.topic,
            message_id=esc.message_id,
            message_seq=esc.message_seq,
            activity_id=esc.activity_id,
            knowledge_item_ids=list(esc.knowledge_item_ids),
            conflict_details=esc.conflict_details,
        )
        for esc in open_core_rows
    ]

    ctx = ActivityRecheckContext(
        org_id=group.org_id,
        group_id=group.id,
        activity=activity,
        activity_version=activity_version,
        reason=reason,
        covers_activity=covers_activity,
        knowledge=knowledge_views,
        open_core_conflicts=open_core_views,
    )

    decision = validate_activity_recheck(
        await deps.gateway.recheck_activity_conflicts(ctx),
        ctx,
    )
    if not decision.resolved_conflict_ids and not decision.new_conflicts:
        return

    newly_created_notifications: list[tuple[int, UUID, str]] = []
    paused_until: datetime | None = None

    # Atomic write transaction respecting strict canonical lock order:
    #   1. groups (FOR KEY SHARE)
    #   2. knowledge_items (id ASC FOR UPDATE)
    #   3. escalations (id ASC FOR UPDATE)
    async with deps.session_factory() as session:
        async with session.begin():
            locked_group = (
                await session.execute(
                    select(Group).where(Group.id == group.id).with_for_update(key_share=True)
                )
            ).scalar_one_or_none()
            if locked_group is None or locked_group.mode == "off":
                return
            if locked_group.needs_resync:
                raise GroupResyncInProgressError(locked_group.id)
            paused_until = locked_group.paused_until

            candidate_item_ids = sorted(
                {iid for conf in decision.new_conflicts for iid in conf.item_ids}
            )
            active_items_by_id: dict[int, KnowledgeItem] = {}
            if candidate_item_ids:
                locked_items = list(
                    (
                        await session.execute(
                            select(KnowledgeItem)
                            .where(
                                KnowledgeItem.group_id == group.id,
                                KnowledgeItem.id.in_(candidate_item_ids),
                            )
                            .order_by(KnowledgeItem.id.asc())
                            .with_for_update()
                        )
                    )
                    .scalars()
                    .all()
                )
                active_items_by_id = {
                    it.id: it
                    for it in locked_items
                    if it.superseded_by is None and it.removed_at is None
                }

            # Lock all conflict escalations for (group.id, activity_id) in ascending id order.
            locked_escs = list(
                (
                    await session.execute(
                        select(Escalation)
                        .where(
                            Escalation.group_id == group.id,
                            Escalation.kind == "conflict",
                            Escalation.activity_id == activity_id,
                        )
                        .order_by(Escalation.id.asc())
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            esc_by_id = {e.id: e for e in locked_escs}

            # 1. Close resolved open leader_vs_core conflicts.
            for cid in decision.resolved_conflict_ids:
                esc = esc_by_id.get(cid)
                if esc is None or esc.status != "open" or not is_core_conflict(esc):
                    continue
                esc.status = "closed"
                esc.closed_reason = "resolved"
                esc.closed_at = now
                esc.closed_by = "core:activity-update"
                esc.resolution = {
                    "action": "core_updated",
                    "activity_id": activity_id,
                    "activity_version": activity_version,
                    "reason": reason,
                }

            # Index remaining open Core conflicts and dismissed versions by sorted item set.
            open_core_by_items: dict[tuple[int, ...], Escalation] = {}
            dismissed_versions_by_items: dict[tuple[int, ...], set[str]] = {}
            for esc in locked_escs:
                if not is_core_conflict(esc):
                    continue
                item_sig = tuple(sorted(set(esc.knowledge_item_ids)))
                if not item_sig:
                    continue
                if esc.status == "open":
                    open_core_by_items[item_sig] = esc
                elif esc.status == "closed" and esc.closed_reason == "dismissed":
                    ver = (esc.conflict_details or {}).get("activity_version")
                    if isinstance(ver, str) and ver:
                        dismissed_versions_by_items.setdefault(item_sig, set()).add(ver)

            # 2. Refresh or open new leader_vs_core conflicts against still-active local items.
            for finding in decision.new_conflicts:
                live_items = [
                    active_items_by_id[iid] for iid in finding.item_ids if iid in active_items_by_id
                ]
                if not live_items:
                    continue
                live_ids = sorted(it.id for it in live_items)
                sig = tuple(live_ids)

                if activity_version in dismissed_versions_by_items.get(sig, set()):
                    continue

                lead_item = live_items[0]
                details: dict[str, Any] = {
                    "summary": finding.description,
                    "leader_quote": lead_item.statement,
                    "leader_message_id": (
                        str(lead_item.source_message_id)
                        if lead_item.source_message_id is not None
                        else None
                    ),
                    "leader_name": names.get(lead_item.author_sub, UNKNOWN_NAME),
                    "core_field": finding.core_field,
                    "core_value": finding.core_value,
                    "activity_version": activity_version,
                    "reason": reason,
                    "origin": "activity_recheck",
                }

                existing_open = open_core_by_items.get(sig)
                if existing_open is not None:
                    # Refresh stale core_value / summary in place without creating duplicates.
                    existing_open.topic = finding.topic
                    existing_open.conflict_details = details
                    # Re-emit idempotent notification (Core deduplicates on `conf-{id}`),
                    # guaranteeing delivery if an earlier attempt failed after DB commit.
                    newly_created_notifications.append(
                        (existing_open.id, existing_open.message_id, finding.description)
                    )
                    continue

                ckey = _conflict_key(activity_id, live_ids)
                anchor_msg_id = _recheck_message_id(group.id, ckey, lease.run_id)
                chat_seqs = [it.source_seq for it in live_items if it.source_seq is not None]
                anchor_seq = max(chat_seqs) if chat_seqs else locked_group.cursor_seq

                # Blanket on_conflict_do_nothing covers BOTH uq_escalations_open_recheck
                # and uq_escalations_group_kind_msg on retry after close/dismiss.
                insert_stmt = (
                    pg_insert(Escalation)
                    .values(
                        group_id=group.id,
                        kind="conflict",
                        origin="activity_recheck",
                        conflict_key=ckey,
                        message_id=anchor_msg_id,
                        message_seq=anchor_seq,
                        asker_sub=None,
                        activity_id=activity_id,
                        topic=finding.topic,
                        knowledge_item_ids=live_ids,
                        conflict_details=details,
                        status="open",
                    )
                    .on_conflict_do_nothing()
                    .returning(Escalation.id, Escalation.message_id)
                )
                created_row = (await session.execute(insert_stmt)).first()
                if created_row is not None:
                    newly_created_notifications.append(
                        (int(created_row[0]), created_row[1], finding.description)
                    )

            await session.flush()

    # 3. Notify group leaders outside DB tx (unless paused).
    is_paused = paused_until is not None and paused_until > now
    if not is_paused:
        for esc_id, msg_id, summary in newly_created_notifications:
            await deps.core.notify_leaders(
                group.id,
                kind="conflict",
                message_id=msg_id,
                summary=summary,
                idempotency_key=f"conf-{esc_id}",
            )
