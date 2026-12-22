"""Synchronous private DM Draft Reply orchestration and deterministic grounding validator.

Invariants:
- Never joins, reads, or posts in Messaging DMs (zero MessagingClient calls).
- Never persists DM text or creates `runs` rows; never logs DM content.
- Never holds a PostgreSQL transaction open across Core or LLM HTTP I/O.
- Strictly enforces org and group boundaries:
  - Only groups verified in local DB matching Core's claimed org_id are trusted.
  - Group-wide items (`activity_id IS NULL`) are loaded ONLY from groups the caller leads.
  - Non-led sibling groups contribute ONLY `activity_id IS NOT NULL` same-org activity knowledge,
    with author/group/message identifiers stripped from returned sources.
  - Other-org activities return public details ONLY (never local org knowledge).
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents import copy as assistant_copy
from campusly_ai.agents.context import (
    ActivityLookupResult,
    DraftReplyContext,
    DraftTurn,
    EscalationView,
    KnowledgeView,
    LedGroupSummary,
)
from campusly_ai.agents.decisions import DraftOutcome, DraftReplyDecision, SourceRef
from campusly_ai.agents.gateway import ModelGateway
from campusly_ai.agents.validation import (
    MAX_REPLY_CHARS,
    format_short_date,
    truncate_text,
)
from campusly_ai.core.client import CoreClient
from campusly_ai.core.models import PublicActivity
from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.knowledge.store import (
    active_org_activity_items,
    open_org_conflicts_touching,
)

DEFAULT_CONFIRMING_NOTE = "Sources conflict on this topic — check the Leader Panel before replying."
DEFAULT_UNDECIDED_DRAFT = "Not decided yet — we'll share an update once confirmed."
DEFAULT_UNANSWERED_NOTE = "No matching activity details or group knowledge found."
DEFAULT_AMBIGUOUS_NOTE = "Multiple activities could match — pick an activity to draft a reply."
DEFAULT_DECLINE_NOTE = "Cannot share another student's private status or non-public data."


class DraftScopeError(Exception):
    """Raised when Core's led_groups fail fail-closed org/sync verification."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class DraftResyncInProgressError(Exception):
    """Raised when a participating group or same-org group is still undergoing F8 resync."""

    def __init__(self, reason: str = "resync_in_progress") -> None:
        super().__init__(reason)
        self.reason = reason


async def _assert_no_org_resync(
    session: AsyncSession,
    allowed_org_ids: frozenset[str],
) -> None:
    """Fail closed if any group in `allowed_org_ids` currently has `needs_resync=True`."""
    if not allowed_org_ids:
        return
    resyncing_gid = (
        await session.execute(
            select(Group.id)
            .where(
                Group.org_id.in_(allowed_org_ids),
                Group.needs_resync.is_(True),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if resyncing_gid is not None:
        raise DraftResyncInProgressError("org_resync_in_progress")


@dataclass(frozen=True)
class DraftSource:
    """Validated source attribution returned to Core/H5 (never exposes messageId or author_sub)."""

    kind: Literal["activity", "knowledge"]
    label: str
    activity_id: int | None = None
    group_id: str | None = None


@dataclass(frozen=True)
class DraftReplyResult:
    """Validated, safe DM draft reply returned to Core/H5."""

    outcome: DraftOutcome
    draft_text: str | None
    note: str | None
    source_label: str
    sources: list[DraftSource]
    topic: str
    activity_id: int | None
    can_save_to_knowledge: bool


def _to_knowledge_view(
    item: KnowledgeItem,
    names: Mapping[str, str],
    *,
    group_name: str | None,
    include_group_id: bool = True,
) -> KnowledgeView:
    return KnowledgeView(
        id=item.id,
        group_id=item.group_id if include_group_id else "",
        group_name=group_name,
        activity_id=item.activity_id,
        topic=item.topic,
        statement=item.statement,
        status=item.status,
        # Never expose source_message_id into DM draft flows.
        source_message_id=None,
        author_name=names.get(item.author_sub, assistant_copy.UNKNOWN_NAME),
        stated_at=item.stated_at,
    )


def _to_sanitized_conflict_view(
    esc: Escalation,
    *,
    led_group_ids: frozenset[str],
) -> EscalationView:
    # Strip conflict_details, message_id, and message_seq for non-led sibling groups.
    is_led = esc.group_id in led_group_ids
    return EscalationView(
        id=esc.id,
        kind=esc.kind,
        topic=esc.topic,
        message_id=esc.message_id if is_led else UUID(int=0),
        message_seq=esc.message_seq if is_led else 0,
        activity_id=esc.activity_id,
        knowledge_item_ids=list(esc.knowledge_item_ids),
        conflict_details=esc.conflict_details if is_led else None,
    )


def _build_draft_sources(
    sources: Sequence[SourceRef],
    *,
    all_activities: Mapping[int, PublicActivity],
    led_knowledge: Mapping[int, KnowledgeView],
    org_knowledge: Mapping[int, KnowledgeView],
) -> tuple[list[DraftSource], str]:
    built: list[DraftSource] = []
    seen_labels: set[str] = set()
    for src in sources[:6]:
        if src.kind == "activity":
            act = all_activities.get(src.ref)
            if act is None:
                continue
            label = f"From {act.title}"[:80]
            if label in seen_labels:
                continue
            seen_labels.add(label)
            built.append(DraftSource(kind="activity", label=label, activity_id=act.id))
        elif src.kind == "knowledge":
            led_item = led_knowledge.get(src.ref)
            if led_item is not None:
                author = led_item.author_name or assistant_copy.UNKNOWN_NAME
                grp_part = f" · {led_item.group_name}" if led_item.group_name else ""
                label = f"{author} · {format_short_date(led_item)}{grp_part}"[:80]
                if label in seen_labels:
                    continue
                seen_labels.add(label)
                built.append(
                    DraftSource(
                        kind="knowledge",
                        label=label,
                        activity_id=led_item.activity_id,
                        group_id=led_item.group_id,
                    )
                )
            else:
                org_item = org_knowledge.get(src.ref)
                if org_item is None:
                    continue
                # Non-led sibling org knowledge: strip author, group_id, group_name, messageId.
                act = (
                    all_activities.get(org_item.activity_id)
                    if org_item.activity_id is not None
                    else None
                )
                label = (
                    f"Organizer note · {act.title}"[:80] if act is not None else "Organizer note"
                )
                if label in seen_labels:
                    continue
                seen_labels.add(label)
                built.append(
                    DraftSource(
                        kind="knowledge",
                        label=label,
                        activity_id=org_item.activity_id,
                        group_id=None,
                    )
                )
    source_label = " · ".join(item.label for item in built[:2])
    return built, source_label


def validate_draft_reply(
    decision: DraftReplyDecision,
    ctx: DraftReplyContext,
    *,
    looked_up: Mapping[int, PublicActivity],
) -> DraftReplyResult:
    """Deterministically validate a model DraftReplyDecision against trusted leader scope."""
    all_activities: dict[int, PublicActivity] = {a.id: a for a in ctx.covered}
    if ctx.hint_activity is not None:
        all_activities[ctx.hint_activity.id] = ctx.hint_activity
    all_activities.update(looked_up)

    led_knowledge = {k.id: k for k in ctx.led_knowledge}
    org_knowledge = {k.id: k for k in ctx.org_knowledge}
    valid_knowledge: dict[int, KnowledgeView] = {**org_knowledge, **led_knowledge}

    conflicted_item_ids: set[int] = set()
    open_conflict_topics: set[str] = set()
    for conf in ctx.open_conflicts:
        conflicted_item_ids.update(conf.knowledge_item_ids)
        open_conflict_topics.add(conf.topic.strip().lower())

    topic = (decision.topic or "general").strip()[:80] or "general"
    resolved_activity_id = decision.activity_id if decision.activity_id in all_activities else None
    target_activity = (
        all_activities.get(resolved_activity_id) if resolved_activity_id is not None else None
    )
    is_other_org_activity = (
        target_activity is not None and target_activity.org_id not in ctx.allowed_org_ids
    )

    def _fallback_unanswered(note: str | None = None) -> DraftReplyResult:
        if is_other_org_activity and target_activity is not None:
            srcs, lbl = _build_draft_sources(
                [SourceRef(kind="activity", ref=target_activity.id)],
                all_activities=all_activities,
                led_knowledge=led_knowledge,
                org_knowledge=org_knowledge,
            )
            return DraftReplyResult(
                outcome=DraftOutcome.PUBLIC_ONLY,
                draft_text=assistant_copy.PUBLIC_UNKNOWN.format(title=target_activity.title),
                note=None,
                source_label=lbl,
                sources=srcs,
                topic=topic,
                activity_id=target_activity.id,
                can_save_to_knowledge=False,
            )
        return DraftReplyResult(
            outcome=DraftOutcome.UNANSWERED,
            draft_text=None,
            note=truncate_text(note, 300) if note and note.strip() else DEFAULT_UNANSWERED_NOTE,
            source_label="",
            sources=[],
            topic=topic,
            activity_id=resolved_activity_id,
            can_save_to_knowledge=True,
        )

    if decision.outcome == DraftOutcome.DECLINE:
        return DraftReplyResult(
            outcome=DraftOutcome.DECLINE,
            draft_text=None,
            note=truncate_text(decision.note, 300)
            if decision.note and decision.note.strip()
            else DEFAULT_DECLINE_NOTE,
            source_label="",
            sources=[],
            topic=topic,
            activity_id=None,
            can_save_to_knowledge=False,
        )

    if decision.outcome == DraftOutcome.UNANSWERED:
        return _fallback_unanswered(decision.note)

    if decision.outcome == DraftOutcome.AMBIGUOUS:
        return DraftReplyResult(
            outcome=DraftOutcome.AMBIGUOUS,
            draft_text=None,
            note=truncate_text(decision.note, 300)
            if decision.note and decision.note.strip()
            else DEFAULT_AMBIGUOUS_NOTE,
            source_label="",
            sources=[],
            topic=topic,
            activity_id=None,
            can_save_to_knowledge=True,
        )

    if decision.outcome == DraftOutcome.CONFIRMING:
        cited_k_ids = {s.ref for s in decision.sources if s.kind == "knowledge"}
        topic_match = topic.lower() in open_conflict_topics
        if not ctx.open_conflicts or (not (cited_k_ids & conflicted_item_ids) and not topic_match):
            return _fallback_unanswered()
        return DraftReplyResult(
            outcome=DraftOutcome.CONFIRMING,
            draft_text=None,
            note=DEFAULT_CONFIRMING_NOTE,
            source_label="",
            sources=[],
            topic=topic,
            activity_id=resolved_activity_id,
            can_save_to_knowledge=False,
        )

    if decision.outcome == DraftOutcome.UNDECIDED:
        pending_sources = [
            s
            for s in decision.sources
            if s.kind == "knowledge"
            and s.ref in valid_knowledge
            and valid_knowledge[s.ref].status == "pending"
        ]
        if not pending_sources:
            return _fallback_unanswered()
        if any(s.ref in conflicted_item_ids for s in pending_sources):
            return DraftReplyResult(
                outcome=DraftOutcome.CONFIRMING,
                draft_text=None,
                note=DEFAULT_CONFIRMING_NOTE,
                source_label="",
                sources=[],
                topic=topic,
                activity_id=resolved_activity_id,
                can_save_to_knowledge=False,
            )
        srcs, lbl = _build_draft_sources(
            pending_sources,
            all_activities=all_activities,
            led_knowledge=led_knowledge,
            org_knowledge=org_knowledge,
        )
        draft_text = (
            truncate_text(decision.draft_text, MAX_REPLY_CHARS)
            if decision.draft_text and decision.draft_text.strip()
            else DEFAULT_UNDECIDED_DRAFT
        )
        return DraftReplyResult(
            outcome=DraftOutcome.UNDECIDED,
            draft_text=draft_text,
            note=None,
            source_label=lbl,
            sources=srcs,
            topic=topic,
            activity_id=resolved_activity_id,
            can_save_to_knowledge=True,
        )

    # ANSWER or PUBLIC_ONLY
    if not decision.draft_text or not decision.draft_text.strip() or not decision.sources:
        return _fallback_unanswered()

    validated_refs: list[SourceRef] = []
    cites_other_org = is_other_org_activity
    cites_allowed_org_activity = False
    cites_knowledge = False
    pending_refs: list[SourceRef] = []

    for src in decision.sources:
        if src.kind == "activity":
            act = all_activities.get(src.ref)
            if act is None:
                return _fallback_unanswered()
            if act.org_id not in ctx.allowed_org_ids:
                cites_other_org = True
            else:
                cites_allowed_org_activity = True
            validated_refs.append(src)
        elif src.kind == "knowledge":
            item = valid_knowledge.get(src.ref)
            if item is None:
                return _fallback_unanswered()
            if item.id in conflicted_item_ids:
                return DraftReplyResult(
                    outcome=DraftOutcome.CONFIRMING,
                    draft_text=None,
                    note=DEFAULT_CONFIRMING_NOTE,
                    source_label="",
                    sources=[],
                    topic=topic,
                    activity_id=resolved_activity_id,
                    can_save_to_knowledge=False,
                )
            cites_knowledge = True
            if item.status == "pending":
                pending_refs.append(src)
            validated_refs.append(src)

    if cites_other_org:
        # Other-org drafts may cite ONLY other-org public activity details.
        # Reject mixed local-org knowledge or allowed-org activity citations fail-closed
        # so ungrounded/local text cannot bleed into an other-org draft.
        other_org_activities = [
            s
            for s in validated_refs
            if s.kind == "activity" and all_activities[s.ref].org_id not in ctx.allowed_org_ids
        ]
        if cites_knowledge or cites_allowed_org_activity or not other_org_activities:
            return _fallback_unanswered()
        suffix = assistant_copy.PUBLIC_ONLY_SUFFIX
        raw_text = decision.draft_text.strip()
        if suffix in raw_text:
            final_text = truncate_text(raw_text, MAX_REPLY_CHARS)
        else:
            max_body = MAX_REPLY_CHARS - len(suffix) - 1
            final_text = f"{truncate_text(raw_text, max_body)} {suffix}"
        srcs, lbl = _build_draft_sources(
            other_org_activities,
            all_activities=all_activities,
            led_knowledge=led_knowledge,
            org_knowledge=org_knowledge,
        )
        return DraftReplyResult(
            outcome=DraftOutcome.PUBLIC_ONLY,
            draft_text=final_text,
            note=None,
            source_label=lbl,
            sources=srcs,
            topic=topic,
            activity_id=resolved_activity_id,
            can_save_to_knowledge=False,
        )

    if pending_refs:
        # Enforce undecided whenever a cited knowledge item is still pending.
        srcs, lbl = _build_draft_sources(
            pending_refs,
            all_activities=all_activities,
            led_knowledge=led_knowledge,
            org_knowledge=org_knowledge,
        )
        return DraftReplyResult(
            outcome=DraftOutcome.UNDECIDED,
            draft_text=DEFAULT_UNDECIDED_DRAFT,
            note=None,
            source_label=lbl,
            sources=srcs,
            topic=topic,
            activity_id=resolved_activity_id,
            can_save_to_knowledge=True,
        )

    final_outcome = (
        DraftOutcome.PUBLIC_ONLY
        if decision.outcome == DraftOutcome.PUBLIC_ONLY
        else DraftOutcome.ANSWER
    )
    text = decision.draft_text.strip()
    if final_outcome == DraftOutcome.PUBLIC_ONLY and assistant_copy.PUBLIC_ONLY_SUFFIX not in text:
        suffix = assistant_copy.PUBLIC_ONLY_SUFFIX
        max_body = MAX_REPLY_CHARS - len(suffix) - 1
        final_body = f"{truncate_text(text, max_body)} {suffix}"
    else:
        final_body = truncate_text(text, MAX_REPLY_CHARS)

    srcs, lbl = _build_draft_sources(
        validated_refs,
        all_activities=all_activities,
        led_knowledge=led_knowledge,
        org_knowledge=org_knowledge,
    )
    return DraftReplyResult(
        outcome=final_outcome,
        draft_text=final_body,
        note=None,
        source_label=lbl,
        sources=srcs,
        topic=topic,
        activity_id=resolved_activity_id,
        can_save_to_knowledge=False,
    )


async def generate_draft_reply(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    core: CoreClient,
    gateway: ModelGateway,
    leader_sub: str,
    led_groups: Sequence[LedGroupSummary],
    message_text: str,
    recent_messages: Sequence[DraftTurn],
    activity_id: int | None = None,
) -> DraftReplyResult:
    """Assemble trusted leader-scoped context, invoke LLM, and return validated DraftReplyResult."""
    requested_by_id = {g.group_id: g for g in led_groups}
    requested_ids = list(requested_by_id.keys())

    # 1. Fail-closed verification of Core's led_groups against local `groups` table.
    async with session_factory() as session:
        db_groups = list(
            (await session.execute(select(Group).where(Group.id.in_(requested_ids))))
            .scalars()
            .all()
        )
        db_group_by_id = {g.id: g for g in db_groups}
        for gid, db_grp in db_group_by_id.items():
            claimed = requested_by_id[gid]
            if db_grp.org_id != claimed.org_id:
                raise DraftScopeError("org_mismatch")

        # Fail closed if ANY claimed led group is absent locally so Core's 409 self-heal triggers.
        if len(db_group_by_id) != len(requested_ids):
            raise DraftScopeError("group_not_synced")

        verified_groups = [requested_by_id[gid] for gid in requested_ids]
        verified_group_ids = frozenset(g.group_id for g in verified_groups)
        allowed_org_ids = frozenset(db_group_by_id[g.group_id].org_id for g in verified_groups)

        # Fail closed if any claimed led group or same-org sibling group is mid-F8-resync
        # so recalled/stale knowledge cannot be served while missed redactions are still scanning.
        if any(db_grp.needs_resync for db_grp in db_group_by_id.values()):
            raise DraftResyncInProgressError("led_group_resync_in_progress")
        await _assert_no_org_resync(session, allowed_org_ids)

    group_names = {g.group_id: g.name for g in verified_groups}

    covered_activity_ids = list(
        dict.fromkeys(aid for g in verified_groups for aid in g.activity_ids)
    )[:50]

    # 2. Fetch public activities with bounded concurrency BEFORE loading sibling org knowledge
    #    so sibling queries strictly filter by activities verified to belong to `allowed_org_ids`.
    fetch_ids: list[int] = list(covered_activity_ids)
    if activity_id is not None and activity_id not in fetch_ids:
        fetch_ids.append(activity_id)

    fetch_sem = asyncio.Semaphore(8)

    async def _fetch_public(aid: int) -> PublicActivity | None:
        async with fetch_sem:
            return await core.public_activity(aid)

    fetched_activities = (
        await asyncio.gather(*(_fetch_public(aid) for aid in fetch_ids)) if fetch_ids else []
    )
    act_by_id: dict[int, PublicActivity] = {a.id: a for a in fetched_activities if a is not None}
    covered = [act_by_id[aid] for aid in covered_activity_ids if aid in act_by_id]
    hint_activity = act_by_id.get(activity_id) if activity_id is not None else None

    verified_same_org_aids_by_org: dict[str, list[int]] = {}
    for act in act_by_id.values():
        if act.org_id in allowed_org_ids:
            verified_same_org_aids_by_org.setdefault(act.org_id, []).append(act.id)

    # 3. Load local led-group knowledge + verified same-org sibling activity knowledge
    #    (activity_id IS NOT NULL only!) + touching open conflicts in one short read session.
    async with session_factory() as session:
        await _assert_no_org_resync(session, allowed_org_ids)
        led_rows = list(
            (
                await session.execute(
                    select(KnowledgeItem)
                    .where(
                        KnowledgeItem.group_id.in_(verified_group_ids),
                        KnowledgeItem.org_id.in_(allowed_org_ids),
                        KnowledgeItem.superseded_by.is_(None),
                        KnowledgeItem.removed_at.is_(None),
                    )
                    .order_by(KnowledgeItem.id.asc())
                )
            )
            .scalars()
            .all()
        )

        # Group-wide items (activity_id IS NULL) from non-led sibling groups are strictly excluded!
        org_rows: list[KnowledgeItem] = []
        for oid, aids in verified_same_org_aids_by_org.items():
            matched = list(
                (
                    await session.execute(
                        select(KnowledgeItem)
                        .where(
                            KnowledgeItem.org_id == oid,
                            KnowledgeItem.group_id.notin_(verified_group_ids),
                            KnowledgeItem.activity_id.in_(aids),
                            KnowledgeItem.superseded_by.is_(None),
                            KnowledgeItem.removed_at.is_(None),
                        )
                        .order_by(KnowledgeItem.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            org_rows.extend(matched)

        all_item_ids_by_org: dict[str, list[int]] = {}
        for item in [*led_rows, *org_rows]:
            all_item_ids_by_org.setdefault(item.org_id, []).append(item.id)

        conflict_rows: list[Escalation] = []
        seen_conf_ids: set[int] = set()
        for oid, item_ids in all_item_ids_by_org.items():
            found_confs = await open_org_conflicts_touching(session, oid, item_ids)
            for conf in found_confs:
                if conf.id not in seen_conf_ids:
                    seen_conf_ids.add(conf.id)
                    conflict_rows.append(conf)

    # Only resolve display names for led-group items (non-led sibling authors are stripped!).
    led_author_subs = [k.author_sub for k in led_rows]
    names = await core.user_names(led_author_subs) if led_author_subs else {}

    led_views = [
        _to_knowledge_view(item, names, group_name=group_names.get(item.group_id))
        for item in led_rows
    ]
    org_views = [
        _to_knowledge_view(item, {}, group_name=None, include_group_id=False) for item in org_rows
    ]
    conflict_views = [
        _to_sanitized_conflict_view(conf, led_group_ids=verified_group_ids)
        for conf in conflict_rows
    ]

    ctx = DraftReplyContext(
        leader_sub=leader_sub,
        allowed_org_ids=allowed_org_ids,
        led_groups=verified_groups,
        message_text=message_text,
        recent_messages=list(recent_messages),
        covered=covered,
        hint_activity=hint_activity,
        led_knowledge=led_views,
        org_knowledge=org_views,
        open_conflicts=conflict_views,
    )

    looked_up: dict[int, PublicActivity] = {}
    extra_org_knowledge: list[KnowledgeView] = []
    extra_conflicts: list[EscalationView] = []
    known_knowledge_ids = {k.id for k in [*led_views, *org_views]}
    known_conflict_ids = {c.id for c in conflict_views}
    org_views_by_act: dict[int, list[KnowledgeView]] = {}
    for view in [*led_views, *org_views]:
        if view.activity_id is not None:
            org_views_by_act.setdefault(view.activity_id, []).append(view)
    conflicts_by_item_id: dict[int, list[EscalationView]] = {}
    for cview in conflict_views:
        for kid in cview.knowledge_item_ids:
            conflicts_by_item_id.setdefault(kid, []).append(cview)

    async def lookup(name: str) -> list[ActivityLookupResult]:
        refs = await core.search_activities(name, limit=5)
        if not refs:
            return []
        fetched = await asyncio.gather(*(core.public_activity(r.id) for r in refs))
        found: list[PublicActivity] = []
        same_org_by_org: dict[str, list[int]] = {}
        for act in fetched:
            if act is not None:
                looked_up[act.id] = act
                found.append(act)
                if act.org_id in allowed_org_ids:
                    same_org_by_org.setdefault(act.org_id, []).append(act.id)

        if same_org_by_org:
            async with session_factory() as session:
                await _assert_no_org_resync(session, allowed_org_ids)
                for oid, aids in same_org_by_org.items():
                    more_items = await active_org_activity_items(
                        session,
                        oid,
                        aids,
                        exclude_group_id="",
                    )
                    more_items = [
                        it
                        for it in more_items
                        if it.group_id not in verified_group_ids
                        and it.id not in known_knowledge_ids
                    ]
                    if not more_items:
                        continue
                    more_confs = await open_org_conflicts_touching(
                        session, oid, [it.id for it in more_items]
                    )
                    for it in more_items:
                        view = _to_knowledge_view(it, {}, group_name=None, include_group_id=False)
                        known_knowledge_ids.add(it.id)
                        extra_org_knowledge.append(view)
                        if view.activity_id is not None:
                            org_views_by_act.setdefault(view.activity_id, []).append(view)
                    for conf in more_confs:
                        if conf.id not in known_conflict_ids:
                            cview = _to_sanitized_conflict_view(
                                conf, led_group_ids=verified_group_ids
                            )
                            known_conflict_ids.add(conf.id)
                            extra_conflicts.append(cview)
                            for kid in cview.knowledge_item_ids:
                                conflicts_by_item_id.setdefault(kid, []).append(cview)

        results: list[ActivityLookupResult] = []
        for act in found:
            if act.org_id not in allowed_org_ids:
                # Strict cross-org isolation: public activity details ONLY!
                results.append(ActivityLookupResult(activity=act))
                continue
            act_k = list(org_views_by_act.get(act.id, ()))
            act_confs: list[EscalationView] = []
            seen_act_c: set[int] = set()
            for kv in act_k:
                for cv in conflicts_by_item_id.get(kv.id, ()):
                    if cv.id not in seen_act_c:
                        act_confs.append(cv)
                        seen_act_c.add(cv.id)
            results.append(
                ActivityLookupResult(
                    activity=act,
                    same_org_knowledge=act_k,
                    open_conflicts=act_confs,
                )
            )
        return results

    raw = await gateway.draft_reply(ctx, lookup=lookup)

    effective_ctx = DraftReplyContext(
        leader_sub=ctx.leader_sub,
        allowed_org_ids=ctx.allowed_org_ids,
        led_groups=ctx.led_groups,
        message_text=ctx.message_text,
        recent_messages=ctx.recent_messages,
        covered=ctx.covered,
        hint_activity=ctx.hint_activity,
        led_knowledge=ctx.led_knowledge,
        org_knowledge=[*ctx.org_knowledge, *extra_org_knowledge],
        open_conflicts=[*ctx.open_conflicts, *extra_conflicts],
    )
    return validate_draft_reply(raw, effective_ctx, looked_up=looked_up)
