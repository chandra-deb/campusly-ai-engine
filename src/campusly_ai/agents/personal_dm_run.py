"""Personal Assistant DM turn and confirmation delivery run handlers."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
from sqlalchemy import select

from campusly_ai.agents.personal_models import (
    ActiveProposalView,
    PersonalAssistantDecision,
    PersonalDmContext,
    PersonalSuggestion,
)
from campusly_ai.agents.personal_prompts import classify_session_window
from campusly_ai.agents.personal_validation import (
    build_v2_proposal_metadata,
    build_v2_reply_metadata,
    build_v2_report_metadata,
    check_ambiguous_volunteer_selection,
)
from campusly_ai.core.client import CoreContractError, CorePermissionDenied, CoreUnavailable
from campusly_ai.core.v2_models import (
    ActivityAttendanceReport,
    AttendanceReportSession,
    CreateActivityBundleAction,
    OrgActivitiesList,
    OrganizerActivityDetail,
    OrganizerOrgContext,
    OrgAttendanceReport,
    ProposalStatus,
    ProposalVariant,
    StudentSearchItem,
    StudentSearchResult,
    ValidateProposalResult,
    canonicalize_v2_actions,
)
from campusly_ai.db.models import PersonalDm
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import Lease, PersonalDmResyncInProgressError
from campusly_ai.messaging.client import MessagingConflict
from campusly_ai.proposals.diff import build_proposal_presentation
from campusly_ai.proposals.store import (
    ProposalExecutingError,
    cancel_active_proposal,
    create_or_revise_proposal,
    get_active_proposal,
    get_revision_by_source_message,
    set_revision_posted_message,
)
from campusly_ai.proposals.time_parse import resolve_local_time_phrase

logger = logging.getLogger(__name__)

ACCESS_REVOKED_BODY = (
    "Organizer access is no longer active for your account, so I can't manage "
    "activities or proposals right now."
)
CONFIRM_VIA_CARD_BODY = (
    "To apply these changes, please tap the approval button on the Proposal Card above — "
    "chat replies never execute writes directly."
)
EXECUTING_LOCK_BODY = (
    "Your approval is currently being applied. Please wait a moment before making further edits."
)


class _ScopedPersonalTools:
    """Read-only + dry-run tool facade bound strictly to trusted `owner_user_id`."""

    def __init__(
        self,
        *,
        deps: Deps,
        owner_user_id: str,
        allowed_org_ids: frozenset[int],
        now_utc: datetime,
        tz_name: str,
    ) -> None:
        self._deps = deps
        self._actor_id = owner_user_id
        self._allowed_org_ids = allowed_org_ids
        self._now_utc = now_utc
        self._tz_name = tz_name
        self.fetched_activities: dict[int, OrganizerActivityDetail] = {}
        self.student_searches: dict[str, list[StudentSearchItem]] = {}

    async def list_org_activities(
        self,
        org_id: int,
        *,
        q: str | None = None,
        statuses: Sequence[str] | None = None,
        session_date: date | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        upcoming_only: bool = False,
        limit: int = 20,
    ) -> OrgActivitiesList:
        if org_id not in self._allowed_org_ids:
            return OrgActivitiesList(org_id=org_id, activities=[])
        return await self._deps.core.list_org_activities(
            org_id,
            actor_id=self._actor_id,
            q=q,
            statuses=statuses,
            session_date=session_date,
            from_date=from_date,
            to_date=to_date,
            upcoming_only=upcoming_only,
            limit=limit,
        )

    async def get_activity_detail(self, activity_id: int) -> OrganizerActivityDetail | None:
        try:
            detail = await self._deps.core.organizer_activity(activity_id, actor_id=self._actor_id)
        except CorePermissionDenied:
            # Distinguish cross-org activity access denial from full organizer role revocation.
            ctx = await self._deps.core.user_context(self._actor_id, actor_id=self._actor_id)
            if ctx is None or not ctx.eligible or not ctx.organizations:
                raise
            return None
        if detail is not None:
            if detail.org_id not in self._allowed_org_ids:
                return None
            self.fetched_activities[detail.id] = detail
        return detail

    async def get_activity_attendance_report(
        self,
        activity_id: int,
        *,
        session_id: int | None = None,
        session_date: date | None = None,
        include_unscanned_window_id: int | None = None,
    ) -> ActivityAttendanceReport | None:
        try:
            report = await self._deps.core.activity_attendance_report(
                activity_id,
                actor_id=self._actor_id,
                session_id=session_id,
                session_date=session_date,
                include_unscanned_window_id=include_unscanned_window_id,
            )
        except CorePermissionDenied:
            ctx = await self._deps.core.user_context(self._actor_id, actor_id=self._actor_id)
            if ctx is None or not ctx.eligible or not ctx.organizations:
                raise
            return None
        if report is not None and report.org_id not in self._allowed_org_ids:
            return None
        return report

    async def get_org_attendance_report(
        self,
        org_id: int,
        *,
        session_date: date | None = None,
        activity_ids: Sequence[int] | None = None,
    ) -> OrgAttendanceReport:
        if org_id not in self._allowed_org_ids:
            return OrgAttendanceReport(org_id=org_id, session_date=session_date, reports=[])
        return await self._deps.core.org_attendance_report(
            org_id,
            actor_id=self._actor_id,
            session_date=session_date,
            activity_ids=activity_ids,
        )

    async def search_students(self, query: str, *, limit: int = 10) -> StudentSearchResult:
        res = await self._deps.core.search_students(query, actor_id=self._actor_id, limit=limit)
        self.student_searches[query.strip()] = list(res.results)
        return res

    async def validate_proposal(
        self,
        org_id: int,
        actions: Sequence[dict[str, Any]],
    ) -> ValidateProposalResult:
        if org_id not in self._allowed_org_ids:
            return ValidateProposalResult(valid=False)
        return await self._deps.core.validate_proposal(
            org_id,
            actions,
            actor_id=self._actor_id,
        )

    def resolve_local_time(self, phrase: str) -> dict[str, object]:
        return resolve_local_time_phrase(phrase, now_utc=self._now_utc, tz_name=self._tz_name)


async def _load_active_personal_dm(deps: Deps, user_id: str) -> PersonalDm | None:
    async with deps.session_factory() as session:
        dm = (
            await session.execute(select(PersonalDm).where(PersonalDm.user_id == user_id))
        ).scalar_one_or_none()
    if dm is None:
        return None
    if dm.needs_resync:
        raise PersonalDmResyncInProgressError(dm.user_id)
    return dm


async def _send_dm_message(
    deps: Deps,
    dm: PersonalDm,
    *,
    client_key: str,
    text: str,
    metadata: dict[str, Any],
    reply_to_seq: int | None = None,
) -> UUID | None:
    msg_client = deps.messaging_for_agent(dm.agent_sub)
    try:
        sent = await msg_client.send(
            dm.conversation_id,
            client_key=client_key,
            text=text,
            reply_to_seq=reply_to_seq,
            metadata=metadata,
        )
        return sent.id
    except MessagingConflict:
        logger.info("personal_dm_reply_already_sent")
        return None
    except CorePermissionDenied:
        deps.tokens.invalidate(dm.agent_sub)
        logger.info("personal_dm_agent_credential_revoked")
        return None


def _extract_existing_volunteer_ids(active: ActiveProposalView | None) -> frozenset[int]:
    if active is None:
        return frozenset()
    ids: set[int] = set()
    for action in active.actions:
        if action.get("type") == "assign_session_volunteers":
            for sid in action.get("student_ids") or []:
                if isinstance(sid, int):
                    ids.add(sid)
    return frozenset(ids)


_MAX_PREFETCH_ORGS = 5


async def _prefetch_today_activities(
    deps: Deps,
    *,
    actor_id: str,
    organizations: Sequence[OrganizerOrgContext],
    now_utc: datetime,
    tz_name: str,
) -> list[ActivityAttendanceReport]:
    """Best-effort prefetch of today's live/scheduled activities for implicit session context."""
    eligible_orgs = [o for o in organizations if "attendance.read_stats" in o.powers][
        :_MAX_PREFETCH_ORGS
    ]
    if not eligible_orgs:
        return []

    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("UTC")

    aware_now = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=UTC)
    local_today = aware_now.astimezone(tz).date()
    utc_today = aware_now.date()
    dates_to_query = [local_today]
    if utc_today != local_today:
        dates_to_query.append(utc_today)
    date_set = set(dates_to_query)

    merged_reports: dict[int, ActivityAttendanceReport] = {}
    merged_sessions: dict[int, dict[int, AttendanceReportSession]] = {}

    for org in eligible_orgs:
        for target_date in dates_to_query:
            try:
                org_report = await deps.core.org_attendance_report(
                    org.org_id,
                    actor_id=actor_id,
                    session_date=target_date,
                )
            except (CoreUnavailable, CoreContractError, CorePermissionDenied) as exc:
                logger.warning(
                    "personal_dm_today_prefetch_failed org_id=%s date=%s error=%s",
                    org.org_id,
                    target_date.isoformat(),
                    exc,
                )
                continue

            for rep in org_report.reports:
                if rep.status in {"CANCELLED", "ARCHIVED"}:
                    continue
                relevant = [
                    s
                    for s in rep.sessions
                    if s.status != "CANCELLED"
                    and (
                        s.session_date in date_set
                        or (
                            s.start_time - timedelta(minutes=30)
                            <= aware_now
                            <= s.end_time + timedelta(hours=1)
                        )
                    )
                ]
                if not relevant:
                    continue
                if rep.activity_id not in merged_reports:
                    merged_reports[rep.activity_id] = rep
                    merged_sessions[rep.activity_id] = {}
                sess_bucket = merged_sessions[rep.activity_id]
                for s in relevant:
                    sess_bucket[s.session_id] = s

    results: list[ActivityAttendanceReport] = []
    for aid, rep in merged_reports.items():
        ordered_sessions = sorted(
            merged_sessions[aid].values(),
            key=lambda s: (s.start_time, s.session_number, s.session_id),
        )
        results.append(rep.model_copy(update={"sessions": ordered_sessions}))

    def _sort_key(rep: ActivityAttendanceReport) -> tuple[int, int]:
        tags = [classify_session_window(s.start_time, s.end_time, aware_now) for s in rep.sessions]
        if "ONGOING NOW" in tags:
            prio = 0
        elif "UPCOMING TODAY" in tags:
            prio = 1
        else:
            prio = 2
        return (prio, rep.activity_id)

    results.sort(key=_sort_key)
    return results


async def _send_revoked_reply(
    deps: Deps,
    dm: PersonalDm,
    *,
    client_key: str,
    reply_to_seq: int | None,
) -> None:
    metadata = build_v2_reply_metadata(
        headline="Access inactive",
        body=ACCESS_REVOKED_BODY,
    )
    try:
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=ACCESS_REVOKED_BODY,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
    except CorePermissionDenied:
        # Agent credential itself was already revoked by Core; fail closed cleanly.
        deps.tokens.invalidate(dm.agent_sub)
        logger.info("personal_dm_agent_credential_revoked")


async def run_personal_dm_turn(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Execute one coalesced Personal Assistant DM turn with zero DB TX held across HTTP I/O."""
    if not lease.messages or lease.personal_dm_user_id is None:
        return

    dm = await _load_active_personal_dm(deps, lease.personal_dm_user_id)
    if dm is None:
        return

    first_msg = lease.messages[0]
    last_msg = lease.messages[-1]
    client_key = f"dm-{first_msg.id}"

    # 1. Verify live organizer eligibility & authorized orgs via Core (ZERO DB TX open!)
    try:
        org_ctx = await deps.core.user_context(dm.user_id, actor_id=dm.user_id)
    except CorePermissionDenied:
        await _send_revoked_reply(deps, dm, client_key=client_key, reply_to_seq=last_msg.seq)
        return

    if org_ctx is None or not org_ctx.eligible or not org_ctx.organizations:
        await _send_revoked_reply(deps, dm, client_key=client_key, reply_to_seq=last_msg.seq)
        return

    tz_name = deps.settings.default_timezone
    orgs_by_id = {o.org_id: o for o in org_ctx.organizations}
    allowed_org_ids = frozenset(orgs_by_id.keys())

    # 1b. Idempotent retry guard: if an earlier attempt already persisted a proposal revision
    # for `first_msg.id` and crashed/timed out before posting the card, re-post that exact card
    # without re-running the LLM or superseding the already-created revision.
    existing_for_turn: tuple[UUID, int, str, str, str, UUID | None] | None = None
    async with deps.session_factory() as session:
        existing_pair = await get_revision_by_source_message(session, dm.user_id, first_msg.id)
        if existing_pair is not None:
            ep, erev = existing_pair
            existing_for_turn = (
                ep.id,
                erev.revision,
                ep.kind,
                erev.title,
                erev.summary,
                erev.posted_message_id,
            )

    if existing_for_turn is not None:
        ep_id, ep_rev, ep_kind, ep_title, ep_summary, ep_posted_id = existing_for_turn
        if ep_posted_id is not None:
            return
        retry_body = f"{ep_title} — {ep_summary}" if ep_summary else ep_title
        card_metadata = build_v2_proposal_metadata(
            headline="Review proposal",
            body=retry_body,
            proposal_id=ep_id,
            revision=ep_rev,
            proposal_kind=ep_kind,
            summary=ep_summary,
        )
        posted_id = await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=retry_body,
            metadata=card_metadata,
            reply_to_seq=last_msg.seq,
        )
        if posted_id is not None:
            async with deps.session_factory() as session:
                async with session.begin():
                    await set_revision_posted_message(session, ep_id, ep_rev, posted_id)
        return

    # 2. Fetch recent DM messages from Messaging (ZERO DB TX open!)
    msg_client = deps.messaging_for_agent(dm.agent_sub)
    try:
        recent_page = await msg_client.history(
            dm.conversation_id,
            limit=deps.settings.personal_dm_recent_messages,
        )
    except CorePermissionDenied:
        deps.tokens.invalidate(dm.agent_sub)
        return

    recent = [m for m in recent_page.messages if m.seq > dm.agent_joined_seq and not m.is_redacted]

    # 3. Load active proposal snapshot in one short DB TX (closed before LLM/Core I/O!)
    active_view: ActiveProposalView | None = None
    async with deps.session_factory() as session:
        async with session.begin():
            active = await get_active_proposal(session, dm.user_id, now=now)
            if active is not None:
                prop, rev = active
                active_view = ActiveProposalView(
                    proposal_id=prop.id,
                    org_id=prop.org_id,
                    org_name=(
                        prop.org_name or orgs_by_id.get(prop.org_id, org_ctx.organizations[0]).name
                    ),
                    revision=rev.revision,
                    status=cast(ProposalStatus, prop.status),
                    kind=prop.kind,
                    title=rev.title,
                    summary=rev.summary,
                    allowed_variants=[cast(ProposalVariant, v) for v in rev.allowed_variants],
                    preferred_variant=cast(ProposalVariant, rev.preferred_variant),
                    cloned_from_activity_id=prop.cloned_from_activity_id,
                    cloned_from_title=prop.cloned_from_title,
                    actions=list(rev.actions),
                    expected_versions=dict(rev.expected_versions),
                )

    # 3b. Best-effort prefetch of today's live/scheduled activities (ZERO DB TX open!)
    today_activities = await _prefetch_today_activities(
        deps,
        actor_id=dm.user_id,
        organizations=org_ctx.organizations,
        now_utc=now,
        tz_name=tz_name,
    )

    # 4. Run Personal Assistant agent with strictly read-only / dry-run tools (ZERO DB TX open!)
    dm_ctx = PersonalDmContext(
        owner_user_id=dm.user_id,
        owner_name=org_ctx.name,
        conversation_id=dm.conversation_id,
        default_timezone=tz_name,
        now_utc=now,
        organizations=list(org_ctx.organizations),
        messages=list(lease.messages),
        recent=recent,
        active_proposal=active_view,
        today_activities=today_activities,
    )
    tools = _ScopedPersonalTools(
        deps=deps,
        owner_user_id=dm.user_id,
        allowed_org_ids=allowed_org_ids,
        now_utc=now,
        tz_name=tz_name,
    )

    try:
        decision = await deps.gateway.personal_assistant(dm_ctx, tools=tools)
    except CorePermissionDenied:
        await _send_revoked_reply(deps, dm, client_key=client_key, reply_to_seq=last_msg.seq)
        return

    # 5. Deterministic validation & side-effect dispatch
    await _dispatch_decision(
        decision=decision,
        dm=dm,
        dm_ctx=dm_ctx,
        tools=tools,
        orgs_by_id={o.org_id: o.name for o in org_ctx.organizations},
        deps=deps,
        client_key=client_key,
        first_msg_id=first_msg.id,
        reply_to_seq=last_msg.seq,
        now=now,
    )


async def _dispatch_decision(
    *,
    decision: PersonalAssistantDecision,
    dm: PersonalDm,
    dm_ctx: PersonalDmContext,
    tools: _ScopedPersonalTools,
    orgs_by_id: dict[int, str],
    deps: Deps,
    client_key: str,
    first_msg_id: UUID,
    reply_to_seq: int,
    now: datetime,
) -> None:
    tz_name = dm_ctx.default_timezone
    active = dm_ctx.active_proposal

    # A. Read-only conversational reply (NEVER touches active proposal!)
    if decision.mode == "reply":
        metadata = build_v2_reply_metadata(
            headline=decision.headline or "Campusly Assistant",
            body=decision.reply_text,
            activity_id=decision.activity_id,
            suggestions=decision.suggestions,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=decision.reply_text,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # B. Read-only attendance / activity report (NEVER touches active proposal!)
    if decision.mode == "report":
        metadata = build_v2_report_metadata(
            headline=decision.headline or "Attendance report",
            body=decision.reply_text,
            report_type=decision.report_type or "attendance",
            metrics=decision.metrics,
            activity_id=decision.activity_id,
            suggestions=decision.suggestions,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=decision.reply_text,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # C. Chat text approval attempt (NEVER executes writes!)
    if decision.mode == "confirm_via_card":
        body = decision.reply_text.strip() or CONFIRM_VIA_CARD_BODY
        lower_body = body.lower()
        if "button" not in lower_body and "card" not in lower_body and "tap" not in lower_body:
            body = CONFIRM_VIA_CARD_BODY
        metadata = build_v2_reply_metadata(
            headline="Tap card to confirm",
            body=body,
            proposal_id=active.proposal_id if active is not None else None,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=body,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # D. Explicit draft cancellation via chat
    if decision.mode == "cancel_proposal":
        try:
            async with deps.session_factory() as session:
                async with session.begin():
                    cancelled = await cancel_active_proposal(session, dm.user_id, now=now)
        except ProposalExecutingError:
            metadata = build_v2_reply_metadata(
                headline="Applying changes",
                body=EXECUTING_LOCK_BODY,
                proposal_id=active.proposal_id if active is not None else None,
            )
            await _send_dm_message(
                deps,
                dm,
                client_key=client_key,
                text=EXECUTING_LOCK_BODY,
                metadata=metadata,
                reply_to_seq=reply_to_seq,
            )
            return

        reply_body = (
            decision.reply_text
            if cancelled is not None
            else "There's no active pending proposal to cancel."
        )
        metadata = build_v2_reply_metadata(
            headline="Cancelled" if cancelled is not None else "No active draft",
            body=reply_body,
            proposal_id=cancelled.id if cancelled is not None else None,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=reply_body,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # E. Propose or Revise Proposal — full deterministic gate + mandatory Core dry-run validate!
    if active is not None and active.status == "executing":
        metadata = build_v2_reply_metadata(
            headline="Applying changes",
            body=EXECUTING_LOCK_BODY,
            proposal_id=active.proposal_id,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=EXECUTING_LOCK_BODY,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # 1. Resolve & enforce authorized org_id
    target_org_id = decision.org_id
    if target_org_id is None and decision.mode == "revise_proposal" and active is not None:
        target_org_id = active.org_id
    if target_org_id is None and len(orgs_by_id) == 1:
        target_org_id = next(iter(orgs_by_id.keys()))

    if target_org_id is None or target_org_id not in orgs_by_id:
        org_chips = [
            PersonalSuggestion(label=name, message=f"Use {name}")
            for _, name in list(orgs_by_id.items())[:4]
        ]
        prompt = "Which organization is this for?"
        metadata = build_v2_reply_metadata(
            headline="Which organization?",
            body=prompt,
            suggestions=org_chips,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=prompt,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    target_org_name = orgs_by_id[target_org_id]

    # 2. Canonicalize & validate actions locally (`extra="forbid"`, 1..10 actions, bundle rule)
    if not decision.actions:
        metadata = build_v2_reply_metadata(
            headline=decision.headline or "More details needed",
            body=decision.reply_text,
            suggestions=decision.suggestions,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=decision.reply_text,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    try:
        typed_actions, canonical_actions = canonicalize_v2_actions(decision.actions)
    except (ValueError, ValidationError) as exc:
        err_body = f"I couldn't prepare that proposal: {exc}"
        metadata = build_v2_reply_metadata(
            headline="Couldn't prepare proposal",
            body=err_body,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=err_body,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # 3. Deterministic volunteer disambiguation check (Anti-Goal #3)
    ambiguous = check_ambiguous_volunteer_selection(
        typed_actions,
        search_results_by_query=tools.student_searches,
        user_messages=dm_ctx.messages,
        recent_messages=dm_ctx.recent,
        existing_proposal_student_ids=_extract_existing_volunteer_ids(active),
    )
    if ambiguous is not None:
        prompt_text, chips = ambiguous
        metadata = build_v2_reply_metadata(
            headline="Which student?",
            body=prompt_text,
            suggestions=chips,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=prompt_text,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # 4. MANDATORY Pre-Card Core Dry-Run Validation (`POST /ai-tools/v2/proposals/validate`)
    try:
        validation = await deps.core.validate_proposal(
            target_org_id,
            canonical_actions,
            actor_id=dm.user_id,
        )
    except CorePermissionDenied:
        try:
            recheck_ctx = await deps.core.user_context(dm.user_id, actor_id=dm.user_id)
        except CorePermissionDenied:
            recheck_ctx = None
        if recheck_ctx is None or not recheck_ctx.eligible or not recheck_ctx.organizations:
            await _send_revoked_reply(deps, dm, client_key=client_key, reply_to_seq=reply_to_seq)
            return
        denied_body = "You don't have organizer permission for that activity or action."
        metadata = build_v2_reply_metadata(
            headline="Permission required",
            body=denied_body,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=denied_body,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    if not validation.valid or not validation.allowed_variants:
        err_msgs = [e.message for e in validation.errors[:4] if e.message.strip()]
        if err_msgs:
            detail = "; ".join(err_msgs)
            body = f"I couldn't prepare that proposal yet: {detail}."
        else:
            body = (
                "Core validation rejected that draft. Please check the dates, times, or settings "
                "and let me know how you'd like to adjust it."
            )
        metadata = build_v2_reply_metadata(
            headline="Needs adjustment",
            body=body,
            suggestions=decision.suggestions,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=body,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # 5. Resolve presentation, variants, and clone attribution
    det_kind, det_title, det_summary = build_proposal_presentation(
        canonical_actions,
        hydrated=validation.hydrated_entities,
        tz_name=tz_name,
    )
    final_title = (decision.title or det_title).strip()[:120]
    final_summary = (decision.summary or det_summary).strip()[:200]

    allowed_variants: list[ProposalVariant] = list(validation.allowed_variants)
    preferred_variant: ProposalVariant
    if decision.preferred_variant is not None and decision.preferred_variant in allowed_variants:
        preferred_variant = decision.preferred_variant
    else:
        preferred_variant = allowed_variants[0]

    cloned_from_id = decision.cloned_from_activity_id
    cloned_from_title = decision.cloned_from_title
    if (
        cloned_from_id is None
        and len(typed_actions) == 1
        and isinstance(typed_actions[0], CreateActivityBundleAction)
        and typed_actions[0].cloned_from_activity_id is not None
    ):
        cloned_from_id = typed_actions[0].cloned_from_activity_id
    if cloned_from_id is not None and not cloned_from_title:
        fetched = tools.fetched_activities.get(cloned_from_id)
        if fetched is not None:
            cloned_from_title = fetched.title
        elif active is not None and active.cloned_from_activity_id == cloned_from_id:
            cloned_from_title = active.cloned_from_title

    persist_mode = "revise" if decision.mode == "revise_proposal" else "propose"

    # 6. Persist Proposal / ProposalRevision in one short DB TX (closed before Messaging send!)
    try:
        async with deps.session_factory() as session:
            async with session.begin():
                proposal, rev, _is_rev = await create_or_revise_proposal(
                    session,
                    owner_user_id=dm.user_id,
                    conversation_id=dm.conversation_id,
                    org_id=target_org_id,
                    org_name=target_org_name,
                    actions=canonical_actions,
                    allowed_variants=allowed_variants,
                    preferred_variant=preferred_variant,
                    publish_blockers=list(validation.publish_blockers),
                    warnings=list(validation.warnings),
                    expected_versions=dict(validation.expected_versions),
                    hydrated_entities=validation.hydrated_entities,
                    kind=det_kind,
                    title=final_title,
                    summary=final_summary,
                    mode=persist_mode,
                    cloned_from_activity_id=cloned_from_id,
                    cloned_from_title=cloned_from_title,
                    model_changes=decision.changes_from_previous,
                    source_message_id=first_msg_id,
                    tz_name=tz_name,
                    ttl_hours=deps.settings.proposal_ttl_hours,
                    now=now,
                )
                proposal_id = proposal.id
                revision_num = rev.revision
    except ProposalExecutingError:
        metadata = build_v2_reply_metadata(
            headline="Applying changes",
            body=EXECUTING_LOCK_BODY,
            proposal_id=active.proposal_id if active is not None else None,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=EXECUTING_LOCK_BODY,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    # 7. Send compact `metadata` v2 Proposal Card pointer to Messaging (ZERO DB TX open!)
    card_metadata = build_v2_proposal_metadata(
        headline=decision.headline or "Review proposal",
        body=decision.reply_text,
        proposal_id=proposal_id,
        revision=revision_num,
        proposal_kind=det_kind,
        summary=final_summary,
        suggestions=decision.suggestions,
    )
    posted_id = await _send_dm_message(
        deps,
        dm,
        client_key=client_key,
        text=decision.reply_text,
        metadata=card_metadata,
        reply_to_seq=reply_to_seq,
    )
    if posted_id is not None:
        async with deps.session_factory() as session:
            async with session.begin():
                await set_revision_posted_message(session, proposal_id, revision_num, posted_id)


async def run_personal_dm_confirmation(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Deliver a concise `metadata` v2 receipt reply in the organizer's DM after finalize."""
    if lease.personal_dm_user_id is None:
        return

    async with deps.session_factory() as session:
        dm = (
            await session.execute(
                select(PersonalDm).where(PersonalDm.user_id == lease.personal_dm_user_id)
            )
        ).scalar_one_or_none()
    if dm is None:
        return

    proposal_id = str(lease.payload.get("proposal_id") or "")
    revision = int(lease.payload.get("revision") or 1)
    prop_status = str(lease.payload.get("proposal_status") or "executed")
    summary = str(lease.payload.get("summary") or "Proposal processed.").strip()
    raw_aid = lease.payload.get("activity_id")
    activity_id = int(raw_aid) if isinstance(raw_aid, int) else None

    headline = "Done" if prop_status == "executed" else "Couldn't apply"
    metadata = build_v2_reply_metadata(
        headline=headline,
        body=summary,
        activity_id=activity_id,
        proposal_id=proposal_id or None,
    )
    safe_pid = proposal_id[:36] if proposal_id else str(lease.run_id)
    client_key = f"prop-{safe_pid}-r{revision}-{prop_status[:4]}"

    try:
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=summary,
            metadata=metadata,
            reply_to_seq=None,
        )
    except CorePermissionDenied:
        deps.tokens.invalidate(dm.agent_sub)
        logger.info("personal_dm_confirmation_permission_revoked")
