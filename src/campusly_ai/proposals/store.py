"""PostgreSQL persistence and state machine for V2 Personal Assistant proposals."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.core.v2_models import (
    SCHEDULER_ACTION_TYPES,
    BeginDecisionOut,
    HydratedEntities,
    ProposalClonedFromOut,
    ProposalDecisionSummaryOut,
    ProposalDetailOut,
    ProposalEditMetaOut,
    ProposalErrorOut,
    ProposalExecutionResultOut,
    ProposalOrigin,
    ProposalStatus,
    ProposalVariant,
    canonicalize_v2_actions,
    compute_proposal_content_hash,
)
from campusly_ai.db.models import PersonalDm, Proposal, ProposalRevision
from campusly_ai.execution.queue import (
    enqueue_personal_dm_confirmation,
    enqueue_personal_dm_inbound_card,
)
from campusly_ai.metrics import METRICS
from campusly_ai.proposals.diff import (
    build_proposal_presentation,
    compute_changes_from_previous,
    compute_edited_action_paths,
)

logger = logging.getLogger(__name__)

MEMBER_REQUEST_OPEN_LIMIT = 5


class ProposalNotFoundError(Exception):
    """Proposal does not exist or belongs to another organizer (`404 proposal_not_found`)."""


class PersonalDmNotFoundError(Exception):
    """Target owner does not have a registered PersonalDm (`404 personal_dm_not_found`)."""


class ProposalExecutingError(Exception):
    """Active proposal is currently locked in `executing` while Core applies changes."""


class ProposalConflictError(Exception):
    """Non-retryable state conflict returned as HTTP 409."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProposalValidationError(Exception):
    """Invalid input semantics returned as HTTP 422."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProposalForbiddenError(Exception):
    """Operation forbidden on this proposal returned as HTTP 403."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def parse_revision_edit_meta(rev: ProposalRevision) -> ProposalEditMetaOut:
    """Parse `ProposalRevision.edit_meta` with AI-baseline fallback for legacy rows."""
    if rev.edit_meta is not None:
        try:
            return ProposalEditMetaOut.model_validate(rev.edit_meta)
        except ValidationError:
            logger.warning(
                "invalid_proposal_edit_meta proposal_id=%s revision=%s",
                rev.proposal_id,
                rev.revision,
            )
    return ProposalEditMetaOut(
        edit_source="ai",
        ai_baseline_revision=rev.revision,
        user_edited_paths=[],
    )


def _extract_source_proposal_uuid(source_proposal_id: str | None) -> str | None:
    """Extract canonical member source proposal UUID prefix from `<uuid>:<revision>`."""
    if not source_proposal_id:
        return None
    prefix = source_proposal_id.split(":", 1)[0].strip()
    try:
        return str(UUID(prefix))
    except (ValueError, TypeError):
        return None


def proposal_to_detail_out(
    proposal: Proposal,
    rev: ProposalRevision,
) -> ProposalDetailOut:
    """Build exact `ProposalDetailOut` wire DTO matching Core & cams-h5 contracts."""
    is_latest = rev.revision == proposal.current_revision
    effective_status = cast(ProposalStatus, proposal.status if is_latest else rev.status)
    allowed: list[ProposalVariant] = (
        [cast(ProposalVariant, v) for v in rev.allowed_variants]
        if is_latest and effective_status == "pending_approval"
        else []
    )
    preferred = cast(ProposalVariant, rev.preferred_variant)

    cloned_from: ProposalClonedFromOut | None = None
    if proposal.cloned_from_activity_id is not None:
        cloned_from = ProposalClonedFromOut(
            activity_id=proposal.cloned_from_activity_id,
            title=proposal.cloned_from_title or f"Activity #{proposal.cloned_from_activity_id}",
        )

    decision_out: ProposalDecisionSummaryOut | None = None
    exec_result_out: ProposalExecutionResultOut | None = None
    error_out: ProposalErrorOut | None = None

    if is_latest:
        if proposal.decision is not None and proposal.decided_at is not None:
            decision_out = ProposalDecisionSummaryOut(
                decision=cast(Literal["approve", "cancel"], proposal.decision),
                variant=(
                    cast(ProposalVariant, proposal.decided_variant)
                    if proposal.decided_variant is not None
                    else None
                ),
                decided_at=proposal.decided_at,
            )
        if proposal.execution_result is not None:
            exec_result_out = ProposalExecutionResultOut.model_validate(proposal.execution_result)
        if proposal.error_code is not None:
            error_out = ProposalErrorOut(
                code=proposal.error_code,
                message=proposal.error_message or proposal.error_code,
            )

    hydrated_out = HydratedEntities()
    if rev.hydrated_entities:
        try:
            hydrated_out = HydratedEntities.model_validate(rev.hydrated_entities)
        except ValidationError:
            logger.warning(
                "invalid_proposal_hydrated_entities proposal_id=%s revision=%s",
                proposal.id,
                rev.revision,
            )

    return ProposalDetailOut(
        proposal_id=str(proposal.id),
        conversation_id=str(proposal.conversation_id),
        org_id=proposal.org_id,
        org_name=proposal.org_name,
        revision=rev.revision,
        status=effective_status,
        origin=cast(ProposalOrigin, proposal.origin),
        requested_by_user_id=proposal.requested_by_user_id,
        requested_by_name=proposal.requested_by_name,
        request_reason=proposal.request_reason,
        kind=proposal.kind,
        title=rev.title,
        summary=rev.summary,
        cloned_from=cloned_from,
        changes_from_previous=list(rev.changes_from_previous),
        allowed_variants=allowed,
        preferred_variant=preferred,
        publish_blockers=list(rev.publish_blockers),
        warnings=list(rev.warnings),
        expires_at=proposal.expires_at,
        created_at=proposal.created_at,
        updated_at=proposal.updated_at,
        actions=list(rev.actions),
        hydrated_entities=hydrated_out,
        decision=decision_out,
        execution_result=exec_result_out,
        error=error_out,
        edit_meta=parse_revision_edit_meta(rev),
    )


async def _expire_if_needed(
    session: AsyncSession,
    proposal: Proposal,
    *,
    now: datetime,
) -> bool:
    """Lazily transition an expired `pending_approval` proposal to `expired`."""
    if proposal.status == "pending_approval" and proposal.expires_at <= now:
        proposal.status = "expired"
        proposal.updated_at = now
        await session.execute(
            update(ProposalRevision)
            .where(
                ProposalRevision.proposal_id == proposal.id,
                ProposalRevision.revision == proposal.current_revision,
                ProposalRevision.status == "pending_approval",
            )
            .values(status="expired")
        )
        await session.flush()
        METRICS.inc("campusly_ai_proposals_expired_total")
        return True
    return False


async def get_active_proposal(
    session: AsyncSession,
    owner_user_id: str,
    *,
    now: datetime,
) -> tuple[Proposal, ProposalRevision] | None:
    """Return the organizer's single active `origin='self'` proposal."""
    proposal = (
        await session.execute(
            select(Proposal)
            .where(
                Proposal.owner_user_id == owner_user_id,
                Proposal.origin == "self",
                Proposal.status.in_(("pending_approval", "executing")),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if proposal is None:
        return None
    if await _expire_if_needed(session, proposal, now=now):
        return None
    rev = (
        await session.execute(
            select(ProposalRevision).where(
                ProposalRevision.proposal_id == proposal.id,
                ProposalRevision.revision == proposal.current_revision,
            )
        )
    ).scalar_one_or_none()
    if rev is None:
        return None
    return proposal, rev


async def get_proposal_detail(
    session_factory: async_sessionmaker[AsyncSession],
    proposal_id: UUID,
    *,
    actor_id: str,
    revision: int | None = None,
    now: datetime,
) -> ProposalDetailOut | None:
    """Load one proposal owned by `actor_id` with lazy TTL expiry committed cleanly."""
    async with session_factory() as session:
        async with session.begin():
            proposal = (
                await session.execute(
                    select(Proposal)
                    .where(
                        Proposal.id == proposal_id,
                        Proposal.owner_user_id == actor_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if proposal is None:
                return None

            await _expire_if_needed(session, proposal, now=now)
            target_rev = revision if revision is not None else proposal.current_revision
            rev = (
                await session.execute(
                    select(ProposalRevision).where(
                        ProposalRevision.proposal_id == proposal.id,
                        ProposalRevision.revision == target_rev,
                    )
                )
            ).scalar_one_or_none()
            if rev is None:
                return None
            return proposal_to_detail_out(proposal, rev)


async def create_or_revise_proposal(
    session: AsyncSession,
    *,
    owner_user_id: str,
    conversation_id: UUID,
    org_id: int,
    org_name: str,
    actions: list[dict[str, Any]],
    allowed_variants: list[ProposalVariant],
    preferred_variant: ProposalVariant,
    publish_blockers: list[str],
    warnings: list[str],
    expected_versions: dict[str, str],
    hydrated_entities: HydratedEntities,
    kind: str,
    title: str,
    summary: str,
    mode: Literal["propose", "revise"],
    cloned_from_activity_id: int | None = None,
    cloned_from_title: str | None = None,
    model_changes: Sequence[str] = (),
    source_message_id: UUID | None = None,
    tz_name: str = "Asia/Shanghai",
    ttl_hours: int = 24,
    now: datetime,
) -> tuple[Proposal, ProposalRevision, bool]:
    """Atomically create a new proposal (`r1`) or revise an active draft (`r1 -> r2`).

    Enforces `uq_proposals_active_owner`:
    - Raises `ProposalExecutingError` if the active proposal is locked in `executing`.
    - In `revise` mode (when an active `pending_approval` proposal exists for the same org):
      marks the previous revision `superseded`, increments `current_revision`, and computes
      `changes_from_previous`.
    - In `propose` mode (or org switch): marks any prior active `pending_approval` proposal
      and its revision `superseded`, flushes, then inserts a brand-new proposal at `r1`.
    """
    active = await get_active_proposal(session, owner_user_id, now=now)
    if active is not None and active[0].status == "executing":
        raise ProposalExecutingError("An approval is currently being applied")

    expires_at = now + timedelta(hours=ttl_hours)

    if mode == "revise" and active is not None and active[0].org_id == org_id:
        proposal, prev_rev = active
        next_revision = proposal.current_revision + 1
        det_changes = compute_changes_from_previous(prev_rev.actions, actions, tz_name=tz_name)
        changes = det_changes or [c.strip()[:140] for c in model_changes if c.strip()][:8]
        if not changes:
            changes = ["Updated proposal details"]

        prev_rev.status = "superseded"
        content_hashes = {
            variant: compute_proposal_content_hash(
                proposal_id=proposal.id,
                revision=next_revision,
                org_id=org_id,
                variant=variant,
                actions=actions,
            )
            for variant in allowed_variants
        }
        new_rev = ProposalRevision(
            proposal_id=proposal.id,
            revision=next_revision,
            status="pending_approval",
            title=title,
            summary=summary,
            actions=actions,
            allowed_variants=list(allowed_variants),
            preferred_variant=preferred_variant,
            publish_blockers=list(publish_blockers),
            warnings=list(warnings),
            changes_from_previous=changes,
            expected_versions=dict(expected_versions),
            hydrated_entities=hydrated_entities.model_dump(mode="json"),
            content_hashes=content_hashes,
            edit_meta={
                "edit_source": "ai",
                "ai_baseline_revision": next_revision,
                "user_edited_paths": [],
            },
            source_message_id=source_message_id,
            created_at=now,
        )
        session.add(new_rev)

        proposal.current_revision = next_revision
        proposal.org_name = org_name
        proposal.kind = kind
        proposal.title = title
        proposal.summary = summary
        proposal.preferred_variant = preferred_variant
        if cloned_from_activity_id is not None:
            if cloned_from_activity_id != proposal.cloned_from_activity_id:
                proposal.cloned_from_activity_id = cloned_from_activity_id
                proposal.cloned_from_title = cloned_from_title
            elif cloned_from_title is not None:
                proposal.cloned_from_title = cloned_from_title
        proposal.expires_at = expires_at
        proposal.updated_at = now
        await session.flush()
        METRICS.inc("campusly_ai_proposals_revised_total")
        return proposal, new_rev, True

    # Supersede any prior active pending_approval proposal BEFORE inserting the new one
    # so partial unique index `uq_proposals_active_owner` is always satisfied.
    if active is not None:
        old_prop, old_rev = active
        old_prop.status = "superseded"
        old_prop.updated_at = now
        old_rev.status = "superseded"
        await session.flush()

    prop_id = uuid4()
    content_hashes = {
        variant: compute_proposal_content_hash(
            proposal_id=prop_id,
            revision=1,
            org_id=org_id,
            variant=variant,
            actions=actions,
        )
        for variant in allowed_variants
    }
    proposal = Proposal(
        id=prop_id,
        owner_user_id=owner_user_id,
        conversation_id=conversation_id,
        org_id=org_id,
        org_name=org_name,
        current_revision=1,
        status="pending_approval",
        kind=kind,
        title=title,
        summary=summary,
        cloned_from_activity_id=cloned_from_activity_id,
        cloned_from_title=cloned_from_title,
        preferred_variant=preferred_variant,
        expires_at=expires_at,
        created_at=now,
        updated_at=now,
    )
    rev = ProposalRevision(
        proposal_id=prop_id,
        revision=1,
        status="pending_approval",
        title=title,
        summary=summary,
        actions=actions,
        allowed_variants=list(allowed_variants),
        preferred_variant=preferred_variant,
        publish_blockers=list(publish_blockers),
        warnings=list(warnings),
        changes_from_previous=[],
        expected_versions=dict(expected_versions),
        hydrated_entities=hydrated_entities.model_dump(mode="json"),
        content_hashes=content_hashes,
        edit_meta={
            "edit_source": "ai",
            "ai_baseline_revision": 1,
            "user_edited_paths": [],
        },
        source_message_id=source_message_id,
        created_at=now,
    )
    session.add(proposal)
    await session.flush()
    session.add(rev)
    await session.flush()
    METRICS.inc("campusly_ai_proposals_created_total")
    return proposal, rev, False


async def get_revision_by_source_message(
    session: AsyncSession,
    owner_user_id: str,
    source_message_id: UUID,
) -> tuple[Proposal, ProposalRevision] | None:
    """Return an existing `origin='self'` proposal revision created for `source_message_id`."""
    row = (
        await session.execute(
            select(Proposal, ProposalRevision)
            .join(ProposalRevision, ProposalRevision.proposal_id == Proposal.id)
            .where(
                Proposal.owner_user_id == owner_user_id,
                Proposal.origin == "self",
                ProposalRevision.source_message_id == source_message_id,
            )
            .order_by(ProposalRevision.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return row[0], row[1]


async def set_revision_posted_message(
    session: AsyncSession,
    proposal_id: UUID,
    revision: int,
    message_id: UUID,
) -> None:
    """Record the Messaging message ID for a posted Proposal Card."""
    await session.execute(
        update(ProposalRevision)
        .where(
            ProposalRevision.proposal_id == proposal_id,
            ProposalRevision.revision == revision,
        )
        .values(posted_message_id=message_id)
    )


async def count_open_member_requests(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    org_id: int,
    requested_by_user_id: str,
    now: datetime,
) -> int:
    """Non-mutating count of open non-expired member requests for `(org_id, requester)`."""
    async with session_factory() as session:
        count = (
            await session.execute(
                select(func.count(Proposal.id)).where(
                    Proposal.origin == "member_request",
                    Proposal.org_id == org_id,
                    Proposal.requested_by_user_id == requested_by_user_id,
                    Proposal.status.in_(("pending_approval", "executing")),
                    Proposal.expires_at > now,
                )
            )
        ).scalar_one()
        return int(count)


async def create_member_request_proposal(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    source_proposal_id: str,
    owner_user_id: str,
    conversation_id: UUID,
    org_id: int,
    org_name: str,
    requested_by_user_id: str,
    requested_by_name: str,
    request_reason: str,
    kind: str,
    title: str,
    summary: str,
    actions: list[dict[str, Any]],
    allowed_variants: list[ProposalVariant],
    preferred_variant: ProposalVariant,
    expected_versions: dict[str, str],
    hydrated_entities: HydratedEntities,
    warnings: list[str],
    ttl_hours: int = 24,
    limit: int = MEMBER_REQUEST_OPEN_LIMIT,
    tz_name: str = "Asia/Shanghai",
    scheduler_slice1_enabled: bool = True,
    now: datetime,
) -> tuple[ProposalDetailOut, bool]:
    """Atomically persist an independent `origin='member_request'` proposal and enqueue card.

    Acquires `pg_advisory_xact_lock(hashtext('mreq:' || org_id || ':' || requester))` to enforce
    the `<= 5` anti-spam cap under concurrent requests, supports idempotent replay on
    `source_proposal_id`, and NEVER touches `origin='self'` drafts owned by `owner_user_id`.
    """
    typed_actions, canonical_actions = canonicalize_v2_actions(actions)
    if not scheduler_slice1_enabled and any(
        a.type in SCHEDULER_ACTION_TYPES for a in typed_actions
    ):
        raise ProposalConflictError(
            "feature_disabled",
            "Scheduled actions are not enabled yet",
        )
    det_kind, det_title, det_summary = build_proposal_presentation(
        canonical_actions,
        hydrated=hydrated_entities,
        tz_name=tz_name,
    )
    resolved_kind = kind.strip() or det_kind
    resolved_title = (title.strip() or det_title)[:120]
    resolved_summary = (summary.strip() or det_summary)[:240]

    async with session_factory() as session:
        async with session.begin():
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
                {"lock_key": f"mreq:{org_id}:{requested_by_user_id}"},
            )

            existing = (
                await session.execute(
                    select(Proposal)
                    .where(Proposal.source_proposal_id == source_proposal_id)
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if existing is not None:
                if (
                    existing.org_id != org_id
                    or existing.owner_user_id != owner_user_id
                    or existing.requested_by_user_id != requested_by_user_id
                ):
                    raise ProposalConflictError(
                        "source_proposal_conflict",
                        "source_proposal_id already exists with different org or principals",
                    )
                await _expire_if_needed(session, existing, now=now)
                existing_rev = (
                    await session.execute(
                        select(ProposalRevision).where(
                            ProposalRevision.proposal_id == existing.id,
                            ProposalRevision.revision == existing.current_revision,
                        )
                    )
                ).scalar_one()
                return proposal_to_detail_out(existing, existing_rev), False

            owner_dm = (
                await session.execute(select(PersonalDm).where(PersonalDm.user_id == owner_user_id))
            ).scalar_one_or_none()
            if owner_dm is None:
                raise PersonalDmNotFoundError("Target owner Personal DM is not registered")
            if owner_dm.conversation_id != conversation_id:
                raise ProposalConflictError(
                    "personal_dm_conflict",
                    "conversation_id does not match the registered Personal DM for owner_user_id",
                )

            # Lazily expire stale open member requests before checking the anti-spam cap.
            open_rows = list(
                (
                    await session.execute(
                        select(Proposal)
                        .where(
                            Proposal.origin == "member_request",
                            Proposal.org_id == org_id,
                            Proposal.requested_by_user_id == requested_by_user_id,
                            Proposal.status.in_(("pending_approval", "executing")),
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            active_open_count = 0
            for row in open_rows:
                if await _expire_if_needed(session, row, now=now):
                    continue
                if row.expires_at > now:
                    active_open_count += 1
            if active_open_count >= limit:
                raise ProposalConflictError(
                    "request_limit_reached",
                    f"Maximum of {limit} open approval requests reached for this organization",
                )

            prop_id = uuid4()
            expires_at = now + timedelta(hours=ttl_hours)
            content_hashes = {
                variant: compute_proposal_content_hash(
                    proposal_id=prop_id,
                    revision=1,
                    org_id=org_id,
                    variant=variant,
                    actions=canonical_actions,
                )
                for variant in allowed_variants
            }
            proposal = Proposal(
                id=prop_id,
                owner_user_id=owner_user_id,
                origin="member_request",
                requested_by_user_id=requested_by_user_id,
                requested_by_name=requested_by_name,
                request_reason=request_reason,
                source_proposal_id=source_proposal_id,
                conversation_id=conversation_id,
                org_id=org_id,
                org_name=org_name,
                current_revision=1,
                status="pending_approval",
                kind=resolved_kind,
                title=resolved_title,
                summary=resolved_summary,
                preferred_variant=preferred_variant,
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
            )
            rev = ProposalRevision(
                proposal_id=prop_id,
                revision=1,
                status="pending_approval",
                title=resolved_title,
                summary=resolved_summary,
                actions=canonical_actions,
                allowed_variants=list(allowed_variants),
                preferred_variant=preferred_variant,
                publish_blockers=[],
                warnings=list(warnings),
                changes_from_previous=[],
                expected_versions=dict(expected_versions),
                hydrated_entities=hydrated_entities.model_dump(mode="json"),
                content_hashes=content_hashes,
                edit_meta={
                    "edit_source": "ai",
                    "ai_baseline_revision": 1,
                    "user_edited_paths": [],
                },
                source_message_id=None,
                created_at=now,
            )
            session.add(proposal)
            await session.flush()
            session.add(rev)
            await session.flush()

            await enqueue_personal_dm_inbound_card(
                session,
                owner_user_id,
                proposal_id=prop_id,
                revision=1,
                now=now,
            )
            METRICS.inc("campusly_ai_proposals_created_total")
            return proposal_to_detail_out(proposal, rev), True


async def cancel_open_proposals_for_removed_dm(
    session: AsyncSession,
    owner_user_id: str,
    *,
    now: datetime,
) -> int:
    """Cancel open proposals owned by `owner_user_id` and notify affected member requesters."""
    open_proposals = list(
        (
            await session.execute(
                select(Proposal)
                .where(
                    Proposal.owner_user_id == owner_user_id,
                    Proposal.status == "pending_approval",
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    requester_ids_to_check = {
        p.requested_by_user_id
        for p in open_proposals
        if p.origin == "member_request"
        and p.requested_by_user_id
        and p.requested_by_user_id != owner_user_id
    }
    existing_requester_dms: set[str] = set()
    if requester_ids_to_check:
        dm_rows = (
            await session.execute(
                select(PersonalDm.user_id).where(
                    PersonalDm.user_id.in_(sorted(requester_ids_to_check))
                )
            )
        ).scalars()
        existing_requester_dms = set(dm_rows.all())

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
        METRICS.inc("campusly_ai_proposals_cancelled_total")

        if (
            prop.origin == "member_request"
            and prop.requested_by_user_id
            and prop.requested_by_user_id in existing_requester_dms
        ):
            await enqueue_personal_dm_confirmation(
                session,
                prop.requested_by_user_id,
                proposal_id=prop.id,
                revision=prop.current_revision,
                receipt_id=None,
                proposal_status="cancelled",
                summary=(
                    "Your request couldn't be completed because the organization President's "
                    "assistant session was reset. Please resubmit if still needed."
                ),
                recipient_role="requester",
                source_proposal_id=_extract_source_proposal_uuid(prop.source_proposal_id),
                dedupe_key_override=(
                    f"dm_confirm:{prop.id}:{prop.current_revision}:dm_removed:"
                    f"{prop.requested_by_user_id}"
                ),
                headline_override="Request closed",
                now=now,
            )

    return len(open_proposals)


async def cancel_active_proposal(
    session: AsyncSession,
    owner_user_id: str,
    *,
    now: datetime,
) -> Proposal | None:
    """Cancel the organizer's active `pending_approval` proposal via chat request."""
    active = await get_active_proposal(session, owner_user_id, now=now)
    if active is None:
        return None
    proposal, rev = active
    if proposal.status == "executing":
        raise ProposalExecutingError("An approval is currently being applied")
    proposal.status = "cancelled"
    proposal.decision = "cancel"
    proposal.decided_variant = None
    proposal.decided_at = now
    proposal.updated_at = now
    rev.status = "cancelled"
    await session.flush()
    METRICS.inc("campusly_ai_proposals_cancelled_total")
    return proposal


async def begin_proposal_decision(
    session_factory: async_sessionmaker[AsyncSession],
    proposal_id: UUID,
    *,
    actor_id: str,
    revision: int,
    decision: Literal["approve", "cancel"],
    variant: ProposalVariant | None,
    now: datetime,
) -> BeginDecisionOut:
    """Atomically lock `(proposal_id, revision)` in one short `FOR UPDATE` transaction.

    Commits lazy TTL expiry cleanly before raising `ProposalConflictError("proposal_expired")`.
    """
    conflict_to_raise: ProposalConflictError | None = None
    not_found = False
    result_out: BeginDecisionOut | None = None

    async with session_factory() as session:
        async with session.begin():
            proposal = (
                await session.execute(
                    select(Proposal)
                    .where(
                        Proposal.id == proposal_id,
                        Proposal.owner_user_id == actor_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if proposal is None:
                not_found = True
            else:
                await _expire_if_needed(session, proposal, now=now)

                if revision < proposal.current_revision:
                    conflict_to_raise = ProposalConflictError(
                        "proposal_superseded",
                        "A newer revision of this proposal exists",
                    )
                elif revision > proposal.current_revision:
                    not_found = True
                elif proposal.status == "expired":
                    conflict_to_raise = ProposalConflictError(
                        "proposal_expired",
                        "This proposal has expired",
                    )
                elif proposal.status == "executing":
                    conflict_to_raise = ProposalConflictError(
                        "proposal_executing",
                        "This proposal is currently being applied",
                    )
                elif proposal.status == "superseded":
                    conflict_to_raise = ProposalConflictError(
                        "proposal_superseded",
                        "This proposal has been superseded",
                    )
                elif proposal.status in ("executed", "cancelled", "failed"):
                    conflict_to_raise = ProposalConflictError(
                        "proposal_already_decided",
                        "This proposal has already been decided",
                    )
                else:
                    rev = (
                        await session.execute(
                            select(ProposalRevision)
                            .where(
                                ProposalRevision.proposal_id == proposal.id,
                                ProposalRevision.revision == revision,
                            )
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if rev is None:
                        not_found = True
                    elif decision == "cancel":
                        proposal.status = "cancelled"
                        proposal.decision = "cancel"
                        proposal.decided_variant = None
                        proposal.decided_at = now
                        proposal.locked_variant = None
                        proposal.updated_at = now
                        rev.status = "cancelled"
                        await session.flush()
                        METRICS.inc("campusly_ai_proposals_cancelled_total")
                        result_out = BeginDecisionOut(
                            proposal_id=str(proposal.id),
                            owner_user_id=proposal.owner_user_id,
                            conversation_id=str(proposal.conversation_id),
                            org_id=proposal.org_id,
                            revision=rev.revision,
                            status="cancelled",
                            origin=cast(ProposalOrigin, proposal.origin),
                            requested_by_user_id=proposal.requested_by_user_id,
                            requested_by_name=proposal.requested_by_name,
                            request_reason=proposal.request_reason,
                            decision="cancel",
                            variant=None,
                            content_hash=None,
                            actions=list(rev.actions),
                            expected_versions=dict(rev.expected_versions),
                        )
                    else:
                        if variant is None or variant not in rev.allowed_variants:
                            conflict_to_raise = ProposalConflictError(
                                "invalid_variant",
                                f"Variant {variant!r} is not allowed for this proposal",
                            )
                        else:
                            canonical_hash = compute_proposal_content_hash(
                                proposal_id=proposal.id,
                                revision=rev.revision,
                                org_id=proposal.org_id,
                                variant=variant,
                                actions=rev.actions,
                            )
                            proposal.status = "executing"
                            proposal.locked_variant = variant
                            proposal.updated_at = now
                            rev.status = "executing"
                            await session.flush()
                            result_out = BeginDecisionOut(
                                proposal_id=str(proposal.id),
                                owner_user_id=proposal.owner_user_id,
                                conversation_id=str(proposal.conversation_id),
                                org_id=proposal.org_id,
                                revision=rev.revision,
                                status="executing",
                                origin=cast(ProposalOrigin, proposal.origin),
                                requested_by_user_id=proposal.requested_by_user_id,
                                requested_by_name=proposal.requested_by_name,
                                request_reason=proposal.request_reason,
                                decision="approve",
                                variant=variant,
                                content_hash=canonical_hash,
                                actions=list(rev.actions),
                                expected_versions=dict(rev.expected_versions),
                            )

    if not_found:
        raise ProposalNotFoundError("Proposal not found")
    if conflict_to_raise is not None:
        raise conflict_to_raise
    if result_out is None:
        raise ProposalNotFoundError("Proposal not found")
    return result_out


async def patch_proposal_draft(
    session_factory: async_sessionmaker[AsyncSession],
    proposal_id: UUID,
    *,
    actor_id: str,
    expected_revision: int,
    actions: Sequence[dict[str, Any]],
    allowed_variants: Sequence[ProposalVariant],
    preferred_variant: ProposalVariant,
    publish_blockers: Sequence[str] = (),
    warnings: Sequence[str] = (),
    expected_versions: dict[str, str] | None = None,
    hydrated_entities: HydratedEntities | None = None,
    reset_to_ai_baseline: bool = False,
    tz_name: str = "Asia/Shanghai",
    scheduler_slice1_enabled: bool = True,
    now: datetime,
) -> ProposalDetailOut:
    """Append an immutable pointerless revision (`rN+1`) for a direct user draft edit.

    Preserves `Proposal.origin='self'` and `Proposal.expires_at`; commits lazy TTL expiry
    before raising `ProposalConflictError("proposal_expired")` on expired drafts.
    """
    try:
        _typed_actions, canonical_actions = canonicalize_v2_actions(actions)
    except (ValueError, ValidationError) as exc:
        raise ProposalValidationError("invalid_actions", str(exc)) from exc

    if not scheduler_slice1_enabled and any(
        a.get("type") in SCHEDULER_ACTION_TYPES
        or (
            a.get("type") == "submit_president_request"
            and isinstance(a.get("requested_action"), dict)
            and a["requested_action"].get("type") == "schedule_action"
        )
        for a in canonical_actions
    ):
        raise ProposalConflictError(
            "feature_disabled",
            "Scheduled actions are disabled in this environment",
        )

    deduped_variants: list[ProposalVariant] = []
    for variant in allowed_variants:
        if variant not in deduped_variants:
            deduped_variants.append(variant)
    if not deduped_variants:
        raise ProposalValidationError(
            "invalid_variant",
            "'allowed_variants' must contain at least one variant",
        )
    if preferred_variant not in deduped_variants:
        raise ProposalValidationError(
            "invalid_variant",
            f"Variant {preferred_variant!r} is not in allowed_variants",
        )

    hydrated = hydrated_entities if hydrated_entities is not None else HydratedEntities()
    expected_ver_map = dict(expected_versions or {})

    not_found = False
    forbidden_to_raise: ProposalForbiddenError | None = None
    conflict_to_raise: ProposalConflictError | None = None
    detail_out: ProposalDetailOut | None = None

    async with session_factory() as session:
        async with session.begin():
            proposal = (
                await session.execute(
                    select(Proposal)
                    .where(
                        Proposal.id == proposal_id,
                        Proposal.owner_user_id == actor_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if proposal is None:
                not_found = True
            elif proposal.origin != "self":
                forbidden_to_raise = ProposalForbiddenError(
                    "member_request_read_only",
                    "Member approval requests cannot be directly edited",
                )
            else:
                await _expire_if_needed(session, proposal, now=now)

                if proposal.status == "expired":
                    conflict_to_raise = ProposalConflictError(
                        "proposal_expired",
                        "This proposal has expired",
                    )
                elif proposal.status == "executing":
                    conflict_to_raise = ProposalConflictError(
                        "proposal_executing",
                        "This proposal is currently being applied",
                    )
                elif proposal.status == "superseded":
                    conflict_to_raise = ProposalConflictError(
                        "proposal_superseded",
                        "This proposal has been superseded",
                    )
                elif proposal.status != "pending_approval":
                    conflict_to_raise = ProposalConflictError(
                        "proposal_already_decided",
                        "This proposal has already been decided",
                    )
                elif proposal.current_revision != expected_revision:
                    conflict_to_raise = ProposalConflictError(
                        "proposal_superseded",
                        "A newer revision of this proposal exists",
                    )
                else:
                    current_rev = (
                        await session.execute(
                            select(ProposalRevision)
                            .where(
                                ProposalRevision.proposal_id == proposal.id,
                                ProposalRevision.revision == proposal.current_revision,
                            )
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if current_rev is None:
                        not_found = True
                    else:
                        prev_meta = parse_revision_edit_meta(current_rev)
                        baseline_rev_num = prev_meta.ai_baseline_revision
                        if baseline_rev_num == current_rev.revision:
                            baseline_rev = current_rev
                        else:
                            fetched_baseline = (
                                await session.execute(
                                    select(ProposalRevision).where(
                                        ProposalRevision.proposal_id == proposal.id,
                                        ProposalRevision.revision == baseline_rev_num,
                                    )
                                )
                            ).scalar_one_or_none()
                            baseline_rev = (
                                fetched_baseline if fetched_baseline is not None else current_rev
                            )
                            baseline_rev_num = baseline_rev.revision

                        user_edited_paths = (
                            []
                            if reset_to_ai_baseline
                            else compute_edited_action_paths(
                                baseline_rev.actions, canonical_actions
                            )
                        )
                        edit_meta_payload = {
                            "edit_source": "user_patch",
                            "ai_baseline_revision": baseline_rev_num,
                            "user_edited_paths": user_edited_paths,
                        }

                        next_revision = proposal.current_revision + 1
                        current_rev.status = "superseded"

                        content_hashes = {
                            variant: compute_proposal_content_hash(
                                proposal_id=proposal.id,
                                revision=next_revision,
                                org_id=proposal.org_id,
                                variant=variant,
                                actions=canonical_actions,
                            )
                            for variant in deduped_variants
                        }
                        resolved_kind, resolved_title, resolved_summary = (
                            build_proposal_presentation(
                                canonical_actions,
                                hydrated=hydrated,
                                tz_name=tz_name,
                            )
                        )
                        changes = compute_changes_from_previous(
                            current_rev.actions,
                            canonical_actions,
                            tz_name=tz_name,
                        )
                        if not changes:
                            if reset_to_ai_baseline:
                                changes = ["Reset draft to AI baseline"]
                            elif preferred_variant != current_rev.preferred_variant:
                                changes = ["Updated approval mode"]
                            else:
                                changes = ["Updated draft details"]

                        new_rev = ProposalRevision(
                            proposal_id=proposal.id,
                            revision=next_revision,
                            status="pending_approval",
                            title=resolved_title,
                            summary=resolved_summary,
                            actions=canonical_actions,
                            allowed_variants=deduped_variants,
                            preferred_variant=preferred_variant,
                            publish_blockers=list(publish_blockers),
                            warnings=list(warnings),
                            changes_from_previous=changes,
                            expected_versions=expected_ver_map,
                            hydrated_entities=hydrated.model_dump(mode="json"),
                            content_hashes=content_hashes,
                            edit_meta=edit_meta_payload,
                            source_message_id=None,
                            posted_message_id=None,
                            created_at=now,
                        )
                        session.add(new_rev)

                        proposal.current_revision = next_revision
                        proposal.kind = resolved_kind
                        proposal.title = resolved_title
                        proposal.summary = resolved_summary
                        proposal.preferred_variant = preferred_variant
                        proposal.updated_at = now
                        await session.flush()
                        METRICS.inc("campusly_ai_proposals_patched_total")
                        detail_out = proposal_to_detail_out(proposal, new_rev)

    if not_found:
        raise ProposalNotFoundError("Proposal not found")
    if forbidden_to_raise is not None:
        raise forbidden_to_raise
    if conflict_to_raise is not None:
        raise conflict_to_raise
    if detail_out is None:
        raise ProposalNotFoundError("Proposal not found")
    return detail_out


async def finalize_proposal_decision(
    session_factory: async_sessionmaker[AsyncSession],
    proposal_id: UUID,
    *,
    actor_id: str,
    revision: int,
    decision: Literal["approve", "cancel"],
    variant: ProposalVariant | None,
    receipt_id: UUID,
    content_hash: str,
    execution_status: Literal["succeeded", "failed", "cancelled"],
    execution_result: ProposalExecutionResultOut | None,
    error: ProposalErrorOut | None,
    revert_to_pending: bool,
    now: datetime,
) -> ProposalDetailOut:
    """Idempotently commit Core's authoritative receipt and enqueue concise DM confirmation."""
    if revert_to_pending and (execution_status != "failed" or decision != "approve"):
        raise ProposalValidationError(
            "invalid_revert",
            "revert_to_pending is only valid when decision='approve' and execution_status='failed'",
        )
    if decision == "cancel" and (execution_status != "cancelled" or variant is not None):
        raise ProposalValidationError(
            "invalid_decision_state",
            "decision='cancel' requires execution_status='cancelled' and variant=None",
        )
    if decision == "approve" and (execution_status == "cancelled" or variant is None):
        raise ProposalValidationError(
            "invalid_decision_state",
            "decision='approve' requires a non-null variant and execution_status in "
            "('succeeded', 'failed')",
        )

    async with session_factory() as session:
        async with session.begin():
            proposal = (
                await session.execute(
                    select(Proposal)
                    .where(
                        Proposal.id == proposal_id,
                        Proposal.owner_user_id == actor_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if proposal is None:
                raise ProposalNotFoundError("Proposal not found")

            rev = (
                await session.execute(
                    select(ProposalRevision)
                    .where(
                        ProposalRevision.proposal_id == proposal.id,
                        ProposalRevision.revision == revision,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if rev is None:
                raise ProposalNotFoundError("Proposal revision not found")

            # Idempotent replay matching an already-committed receipt_id
            if (
                not revert_to_pending
                and proposal.receipt_id == receipt_id
                and proposal.current_revision == revision
                and proposal.status in ("executed", "cancelled", "failed")
            ):
                return proposal_to_detail_out(proposal, rev)

            # Handle transient pre-commit abort revert (`executing` -> `pending_approval`)
            if revert_to_pending:
                if (
                    proposal.current_revision != revision
                    or proposal.status != "executing"
                    or rev.status != "executing"
                ):
                    raise ProposalConflictError(
                        "proposal_state_conflict",
                        "Proposal is not currently executing this revision",
                    )
                if proposal.locked_variant is not None and variant != proposal.locked_variant:
                    raise ProposalConflictError(
                        "invalid_variant",
                        f"Variant {variant!r} does not match locked variant "
                        f"{proposal.locked_variant!r}",
                    )
                proposal.locked_variant = None
                proposal.updated_at = now
                if proposal.expires_at <= now:
                    proposal.status = "expired"
                    rev.status = "expired"
                    METRICS.inc("campusly_ai_proposals_expired_total")
                else:
                    proposal.status = "pending_approval"
                    rev.status = "pending_approval"
                await session.flush()
                return proposal_to_detail_out(proposal, rev)

            # Reject conflicting replay with a different receipt_id on a terminally decided proposal
            if proposal.status in ("executed", "cancelled", "failed"):
                if (
                    proposal.status == "cancelled"
                    and execution_status == "cancelled"
                    and proposal.receipt_id is None
                    and proposal.current_revision == revision
                ):
                    # First receipt sync for a cancel already transitioned during begin-decision
                    proposal.receipt_id = receipt_id
                    proposal.updated_at = now
                    await session.flush()
                    if (
                        proposal.origin == "member_request"
                        and proposal.requested_by_user_id
                        and proposal.requested_by_user_id != proposal.owner_user_id
                    ):
                        req_dm_exists = (
                            await session.execute(
                                select(PersonalDm.user_id).where(
                                    PersonalDm.user_id == proposal.requested_by_user_id
                                )
                            )
                        ).scalar_one_or_none()
                        if req_dm_exists is not None:
                            await enqueue_personal_dm_confirmation(
                                session,
                                proposal.requested_by_user_id,
                                proposal_id=proposal.id,
                                revision=revision,
                                receipt_id=receipt_id,
                                proposal_status="cancelled",
                                summary=(
                                    f"Your organization President declined your request: "
                                    f"{rev.title}."
                                ),
                                recipient_role="requester",
                                source_proposal_id=_extract_source_proposal_uuid(
                                    proposal.source_proposal_id
                                ),
                                now=now,
                            )
                    return proposal_to_detail_out(proposal, rev)
                raise ProposalConflictError(
                    "proposal_already_decided",
                    "Proposal already finalized with a different receipt",
                )

            # Reject finalizing a non-current revision while a different revision is executing.
            if proposal.current_revision != revision and proposal.status == "executing":
                raise ProposalConflictError(
                    "proposal_executing",
                    "A different revision of this proposal is currently executing",
                )

            # Expired proposals reject non-succeeded finalizes; only Core crash reconciliation
            # of an already-committed approval receipt may finalize to executed.
            if proposal.status == "expired" or rev.status == "expired":
                if execution_status != "succeeded":
                    raise ProposalConflictError(
                        "proposal_expired",
                        "This proposal has expired",
                    )

            # Superseded revision or superseded proposal: reject non-succeeded finalizes so a
            # stale revision can never overwrite an active newer revision or superseded proposal.
            is_superseded_target = (
                proposal.current_revision != revision
                or proposal.status == "superseded"
                or rev.status == "superseded"
            )
            if is_superseded_target and execution_status != "succeeded":
                raise ProposalConflictError(
                    "proposal_superseded",
                    "Proposal revision was superseded",
                )

            # Verify allowed variant, executing lock match, and canonical content_hash.
            if decision == "approve":
                if variant is None or variant not in rev.allowed_variants:
                    raise ProposalConflictError(
                        "invalid_variant",
                        f"Variant {variant!r} is not allowed for this proposal",
                    )
                if (
                    proposal.status == "executing"
                    and proposal.locked_variant is not None
                    and variant != proposal.locked_variant
                ):
                    raise ProposalConflictError(
                        "invalid_variant",
                        f"Variant {variant!r} does not match locked variant "
                        f"{proposal.locked_variant!r}",
                    )
                if execution_status == "succeeded":
                    expected_hash = compute_proposal_content_hash(
                        proposal_id=proposal.id,
                        revision=revision,
                        org_id=proposal.org_id,
                        variant=variant,
                        actions=rev.actions,
                    )
                    stored_hash = rev.content_hashes.get(variant)
                    if (
                        stored_hash is not None and stored_hash.lower() != expected_hash
                    ) or content_hash.lower() != expected_hash:
                        raise ProposalConflictError(
                            "content_hash_mismatch",
                            "Finalized content_hash does not match stored revision actions",
                        )

            mapped_status: ProposalStatus
            if execution_status == "succeeded":
                mapped_status = "executed"
                METRICS.inc("campusly_ai_proposals_executed_total")
            elif execution_status == "cancelled":
                mapped_status = "cancelled"
                METRICS.inc("campusly_ai_proposals_cancelled_total")
            else:
                mapped_status = "failed"
                METRICS.inc("campusly_ai_proposals_failed_total")

            # If Core crash-reconciled an approved receipt for an older revision, mark any newer
            # pending revisions superseded and align current_revision to the executed revision.
            if proposal.current_revision != revision:
                await session.execute(
                    update(ProposalRevision)
                    .where(
                        ProposalRevision.proposal_id == proposal.id,
                        ProposalRevision.revision != revision,
                        ProposalRevision.status == "pending_approval",
                    )
                    .values(status="superseded")
                )
                proposal.current_revision = revision
                proposal.title = rev.title
                proposal.summary = rev.summary
                proposal.preferred_variant = rev.preferred_variant

            proposal.status = mapped_status
            proposal.decision = decision
            proposal.decided_variant = variant
            proposal.decided_at = now
            proposal.locked_variant = None
            proposal.receipt_id = receipt_id
            proposal.execution_result = (
                execution_result.model_dump(mode="json") if execution_result is not None else None
            )
            proposal.error_code = error.code if error is not None else None
            proposal.error_message = error.message if error is not None else None
            proposal.updated_at = now
            rev.status = mapped_status
            await session.flush()

            # Enqueue concise DM confirmation reply asynchronously (zero HTTP I/O in DB TX!)
            if execution_status in ("succeeded", "failed"):
                dm_exists = (
                    await session.execute(
                        select(PersonalDm.user_id).where(
                            PersonalDm.user_id == proposal.owner_user_id
                        )
                    )
                ).scalar_one_or_none()
                if execution_status == "succeeded":
                    confirm_summary = (
                        execution_result.summary
                        if execution_result is not None and execution_result.summary.strip()
                        else f"Completed: {rev.title}."
                    )
                else:
                    confirm_summary = (
                        error.message
                        if error is not None and error.message.strip()
                        else f"Couldn't apply {rev.title}."
                    )
                act_id = execution_result.activity_id if execution_result is not None else None
                grp_cid = (
                    execution_result.group_conversation_id if execution_result is not None else None
                )
                follow_ups = (
                    list(execution_result.follow_up_suggestions)
                    if execution_status == "succeeded"
                    and execution_result is not None
                    and execution_result.follow_up_suggestions
                    else None
                )
                if dm_exists is not None:
                    await enqueue_personal_dm_confirmation(
                        session,
                        proposal.owner_user_id,
                        proposal_id=proposal.id,
                        revision=revision,
                        receipt_id=receipt_id,
                        proposal_status=mapped_status,
                        summary=confirm_summary,
                        activity_id=act_id,
                        group_conversation_id=grp_cid,
                        recipient_role="owner",
                        suggestions=follow_ups,
                        now=now,
                    )
                if (
                    proposal.origin == "member_request"
                    and proposal.requested_by_user_id
                    and proposal.requested_by_user_id != proposal.owner_user_id
                ):
                    req_dm_exists = (
                        await session.execute(
                            select(PersonalDm.user_id).where(
                                PersonalDm.user_id == proposal.requested_by_user_id
                            )
                        )
                    ).scalar_one_or_none()
                    if req_dm_exists is not None:
                        req_summary = (
                            f"Your organization President approved your request ({rev.title}): "
                            f"{confirm_summary}"
                            if execution_status == "succeeded"
                            else f"Your request ({rev.title}) couldn't be applied: "
                            f"{confirm_summary}"
                        )
                        await enqueue_personal_dm_confirmation(
                            session,
                            proposal.requested_by_user_id,
                            proposal_id=proposal.id,
                            revision=revision,
                            receipt_id=receipt_id,
                            proposal_status=mapped_status,
                            summary=req_summary,
                            activity_id=act_id,
                            group_conversation_id=grp_cid,
                            recipient_role="requester",
                            source_proposal_id=_extract_source_proposal_uuid(
                                proposal.source_proposal_id
                            ),
                            now=now,
                        )
            elif (
                execution_status == "cancelled"
                and proposal.origin == "member_request"
                and proposal.requested_by_user_id
                and proposal.requested_by_user_id != proposal.owner_user_id
            ):
                req_dm_exists = (
                    await session.execute(
                        select(PersonalDm.user_id).where(
                            PersonalDm.user_id == proposal.requested_by_user_id
                        )
                    )
                ).scalar_one_or_none()
                if req_dm_exists is not None:
                    await enqueue_personal_dm_confirmation(
                        session,
                        proposal.requested_by_user_id,
                        proposal_id=proposal.id,
                        revision=revision,
                        receipt_id=receipt_id,
                        proposal_status="cancelled",
                        summary=(
                            f"Your organization President declined your request: {rev.title}."
                        ),
                        recipient_role="requester",
                        source_proposal_id=_extract_source_proposal_uuid(
                            proposal.source_proposal_id
                        ),
                        now=now,
                    )

            return proposal_to_detail_out(proposal, rev)
