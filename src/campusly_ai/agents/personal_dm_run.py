"""Personal Assistant DM turn and confirmation delivery run handlers."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import ValidationError
from sqlalchemy import select, update

from campusly_ai.agents.personal_models import (
    ActiveProposalView,
    PersonalAssistantDecision,
    PersonalDmContext,
    PersonalSuggestion,
)
from campusly_ai.agents.personal_prompts import classify_session_window
from campusly_ai.agents.personal_validation import (
    MAX_V2_SUGGESTIONS,
    build_v2_proposal_metadata,
    build_v2_reply_metadata,
    build_v2_report_metadata,
    check_ambiguous_volunteer_selection,
)
from campusly_ai.core.client import CoreContractError, CorePermissionDenied, CoreUnavailable
from campusly_ai.core.v2_models import (
    SCHEDULABLE_ACTION_TYPES,
    SCHEDULE_MANAGEMENT_ACTION_TYPES,
    SCHEDULER_ACTION_TYPES,
    VERSIONED_SCHEDULE_ACTION_TYPES,
    ActivityAttendanceReport,
    AttendanceReportSession,
    CreateActivityBundleAction,
    OrgActivitiesList,
    OrganizerActivityDetail,
    OrganizerContext,
    OrganizerOrgContext,
    OrgAttendanceReport,
    OrgGroupsListOut,
    OrgMemberListOut,
    OrgPowerAuditOut,
    PowerCatalogOut,
    ProposalStatus,
    ProposalValidationErrorItem,
    ProposalVariant,
    ScheduleActionRequestPayload,
    ScheduledActionDetailOut,
    ScheduledActionsListOut,
    ScheduledActionSummaryOut,
    StudentSearchItem,
    StudentSearchResult,
    SubmitPresidentRequestAction,
    V2Action,
    ValidateProposalResult,
    canonicalize_v2_actions,
)
from campusly_ai.db.models import KnowledgeItem, PersonalDm, Proposal, ProposalRevision
from campusly_ai.deps import Deps
from campusly_ai.execution.queue import Lease, PersonalDmResyncInProgressError
from campusly_ai.knowledge.store import (
    active_items_for_groups,
    is_core_conflict,
    list_escalations_for_groups,
)
from campusly_ai.messaging.client import (
    MessagingConflict,
    MessagingCursorExpired,
    MessagingProtocolError,
    MessagingRetryable,
    MessagingScopeDenied,
    MessagingUnauthorized,
    MessagingUnavailable,
)
from campusly_ai.proposals.diff import build_proposal_presentation
from campusly_ai.proposals.store import (
    ProposalExecutingError,
    cancel_active_proposal,
    create_or_revise_proposal,
    get_active_proposal,
    get_revision_by_source_message,
    parse_revision_edit_meta,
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

# Canonical action-type -> Core operational power OR governance sentinel mapping matching
# `CAMS` `personal_assistant_executor.py` and `core-command-center-v3-m2.md` §5.2 verbatim.
GOVERNANCE_MANAGE_MEMBERS = "org.manage_members"
GOVERNANCE_REAL_PRESIDENT = "org.real_president"

_ACTION_REQUIRED_POWER: dict[str, str] = {
    "create_activity_bundle": "activity.create",
    "update_activity": "activity.edit",
    "add_session": "activity.edit",
    "update_session": "activity.edit",
    "delete_session": "activity.edit",
    "publish_activity": "activity.publish",
    "create_attendance_window": "attendance.manage",
    "extend_attendance_window": "attendance.manage",
    "activate_attendance_window": "attendance.manage",
    "deactivate_attendance_window": "attendance.manage",
    "assign_session_volunteers": "volunteer.manage",
    "remove_session_volunteer": "volunteer.manage",
    "post_group_notice": "group_notice.send",
    "answer_group_escalation": "group_assistant.manage",
    "resolve_group_conflict": "group_assistant.manage",
    "dismiss_group_escalation": "group_assistant.manage",
    "add_group_knowledge": "group_assistant.manage",
    "update_group_knowledge": "group_assistant.manage",
    "remove_group_knowledge": "group_assistant.manage",
    "add_org_member": GOVERNANCE_MANAGE_MEMBERS,
    "update_org_member_powers": GOVERNANCE_MANAGE_MEMBERS,
    "update_org_member_title": GOVERNANCE_MANAGE_MEMBERS,
    "remove_org_member": GOVERNANCE_MANAGE_MEMBERS,
    "add_org_group_leader": GOVERNANCE_MANAGE_MEMBERS,
    "assign_acting_president": GOVERNANCE_REAL_PRESIDENT,
    "revoke_acting_president": GOVERNANCE_REAL_PRESIDENT,
    "submit_president_request": "personal_assistant.use",
}

_STUDENT_SEARCH_POWERS: frozenset[str] = frozenset({"volunteer.manage", "registration.review"})
_MISSING_PUBLISH_POWER_BLOCKER = "Missing activity.publish permission."


def _canonical_uuid_or_raw(value: str) -> str:
    cleaned = value.strip()
    try:
        return str(UUID(cleaned))
    except (ValueError, TypeError):
        return cleaned


def _contains_scheduler_action(actions: Sequence[V2Action | Mapping[str, Any]]) -> bool:
    """Return True if any action uses V3 Slice 1 scheduling (including member-request wrapper)."""
    for action in actions:
        if isinstance(action, Mapping):
            atype = action.get("type")
            if isinstance(atype, str) and atype in SCHEDULER_ACTION_TYPES:
                return True
            if atype == "submit_president_request":
                req = action.get("requested_action")
                if isinstance(req, Mapping) and req.get("type") == "schedule_action":
                    return True
        else:
            if action.type in SCHEDULER_ACTION_TYPES:
                return True
            if isinstance(action, SubmitPresidentRequestAction) and isinstance(
                action.requested_action, ScheduleActionRequestPayload
            ):
                return True
    return False


def _resolve_relative_anchor_utc(
    detail: OrganizerActivityDetail,
    trigger: Mapping[str, Any],
) -> datetime | None:
    """Compute exact UTC `anchor_ts + offset_minutes` for a `relative_to_event` trigger."""
    anchor = trigger.get("anchor")
    raw_offset = trigger.get("offset_minutes")
    if (
        not isinstance(anchor, str)
        or not isinstance(raw_offset, int)
        or isinstance(raw_offset, bool)
    ):
        return None
    anchor_ts: datetime | None = None
    if anchor == "activity_start":
        anchor_ts = detail.start_date
    elif anchor == "activity_end":
        anchor_ts = detail.end_date
    elif anchor == "registration_open":
        anchor_ts = detail.registration_open
    elif anchor == "registration_close":
        anchor_ts = detail.registration_close
    elif anchor in ("session_start", "session_end"):
        sid = trigger.get("session_id")
        if isinstance(sid, int) and not isinstance(sid, bool):
            for sess in detail.sessions:
                if sess.id == sid:
                    anchor_ts = sess.start_time if anchor == "session_start" else sess.end_time
                    break
    if anchor_ts is None:
        return None
    aware = anchor_ts if anchor_ts.tzinfo is not None else anchor_ts.replace(tzinfo=UTC)
    return aware.astimezone(UTC) + timedelta(minutes=raw_offset)


def required_power_for_action(
    action: V2Action | Mapping[str, Any],
    *,
    scheduled_action_types: Mapping[str, str] | None = None,
) -> str:
    """Return the Core operational power or governance sentinel required for one `V2Action`.

    For `schedule_action`, descends into the inner `action` to enforce its exact operational
    authority. For `reschedule_scheduled_action` / `resume_scheduled_action`, checks the
    underlying scheduled action's inner authority when known (via `scheduled_action_types` or
    an explicit `action_type` field) and otherwise requires `personal_assistant.use`.
    For `cancel_scheduled_action`, requires `personal_assistant.use` (owner-only).
    """
    action_type = action.get("type") if isinstance(action, Mapping) else action.type

    if action_type == "schedule_action":
        inner = (
            action.get("action") if isinstance(action, Mapping) else getattr(action, "action", None)
        )
        if isinstance(inner, Mapping):
            inner_type = inner.get("type")
        elif inner is not None and hasattr(inner, "type"):
            inner_type = inner.type
        else:
            inner_type = None
        if not isinstance(inner_type, str) or inner_type not in SCHEDULABLE_ACTION_TYPES:
            raise ValueError(f"Unsupported SchedulableAction type: {inner_type!r}")
        return _ACTION_REQUIRED_POWER[inner_type]

    if action_type == "cancel_scheduled_action":
        return "personal_assistant.use"

    if action_type in ("reschedule_scheduled_action", "resume_scheduled_action"):
        inner_type_resolved: str | None = None
        sid = (
            action.get("scheduled_action_id")
            if isinstance(action, Mapping)
            else getattr(action, "scheduled_action_id", None)
        )
        canonical_sid = _canonical_uuid_or_raw(sid) if isinstance(sid, str) else None
        if (
            scheduled_action_types is not None
            and canonical_sid is not None
            and canonical_sid in scheduled_action_types
        ):
            inner_type_resolved = scheduled_action_types[canonical_sid]
        elif isinstance(action, Mapping) and isinstance(action.get("action_type"), str):
            inner_type_resolved = action["action_type"]
        if inner_type_resolved is not None:
            if inner_type_resolved not in SCHEDULABLE_ACTION_TYPES:
                raise ValueError(
                    f"Unsupported scheduled inner action type: {inner_type_resolved!r}"
                )
            return _ACTION_REQUIRED_POWER[inner_type_resolved]
        return "personal_assistant.use"

    if not isinstance(action_type, str) or action_type not in _ACTION_REQUIRED_POWER:
        raise ValueError(f"Unsupported V2Action type: {action_type!r}")
    return _ACTION_REQUIRED_POWER[action_type]


def _can_view_org_team(org: OrganizerOrgContext | None) -> bool:
    if org is None:
        return False
    return org.role == "PRESIDENT" or org.can_manage_members


def _find_missing_action_powers(
    actions: Sequence[V2Action | Mapping[str, Any]],
    granted_powers: frozenset[str],
    *,
    org_context: OrganizerOrgContext | None = None,
    scheduled_action_types: Mapping[str, str] | None = None,
) -> list[tuple[int, str, str]]:
    """Return `(action_index, action_type, required_power)` for every unauthorized action."""
    missing: list[tuple[int, str, str]] = []
    for idx, action in enumerate(actions):
        req_power = required_power_for_action(action, scheduled_action_types=scheduled_action_types)
        action_type = action["type"] if isinstance(action, Mapping) else action.type
        if req_power == GOVERNANCE_MANAGE_MEMBERS:
            if org_context is None or not org_context.can_manage_members:
                missing.append((idx, str(action_type), req_power))
        elif req_power == GOVERNANCE_REAL_PRESIDENT:
            if org_context is None or not org_context.can_manage_acting_presidents:
                missing.append((idx, str(action_type), req_power))
        elif action_type == "submit_president_request":
            if "personal_assistant.use" not in granted_powers:
                missing.append((idx, str(action_type), "personal_assistant.use"))
        elif req_power not in granted_powers:
            missing.append((idx, str(action_type), req_power))

        if action_type in ("create_activity_bundle", "publish_activity"):
            has_launch_notice = (
                action.get("post_publish_notice") is not None
                if isinstance(action, Mapping)
                else getattr(action, "post_publish_notice", None) is not None
            )
            if has_launch_notice and "group_notice.send" not in granted_powers:
                missing.append((idx, str(action_type), "group_notice.send"))
    return missing


def _format_missing_powers_reply(
    missing_powers: Sequence[str],
    *,
    org_name: str | None = None,
) -> str:
    unique = sorted(set(missing_powers))
    readable = [
        "organization team management access (org.manage_members)"
        if p == GOVERNANCE_MANAGE_MEMBERS
        else "Real Organization President role (org.real_president)"
        if p == GOVERNANCE_REAL_PRESIDENT
        else p
        for p in unique
    ]
    powers_text = ", ".join(readable)
    org_clause = f" for {org_name}" if org_name else ""
    if len(unique) == 1:
        return (
            f"You don't have the {powers_text} permission{org_clause}. "
            "Please ask your organization President if you need access."
        )
    return (
        f"You don't have the required permissions ({powers_text}){org_clause}. "
        "Please ask your organization President if you need access."
    )


def _clamp_drafter_validation(
    result: ValidateProposalResult,
    typed_actions: Sequence[V2Action],
    granted_powers: frozenset[str],
) -> ValidateProposalResult:
    """Ensure `create_activity_bundle` stays draft-only when `activity.publish` is absent."""
    if (
        not result.valid
        or len(typed_actions) != 1
        or not isinstance(typed_actions[0], CreateActivityBundleAction)
        or "activity.publish" in granted_powers
    ):
        return result

    filtered_variants: list[ProposalVariant] = [
        v for v in result.allowed_variants if v != "publish"
    ]
    if not filtered_variants and "publish" in result.allowed_variants:
        filtered_variants = ["draft"]

    blockers = list(result.publish_blockers)
    if not any("activity.publish" in b for b in blockers):
        blockers.append(_MISSING_PUBLISH_POWER_BLOCKER)

    return result.model_copy(
        update={
            "allowed_variants": filtered_variants,
            "publish_blockers": blockers,
        }
    )


class _ScopedPersonalTools:
    """Read-only + dry-run tool facade bound to trusted `owner_user_id` and per-org powers."""

    def __init__(
        self,
        *,
        deps: Deps,
        owner_user_id: str,
        org_powers: Mapping[int, frozenset[str]],
        org_names: Mapping[int, str] | None = None,
        org_contexts: Mapping[int, OrganizerOrgContext] | None = None,
        known_activity_orgs: Mapping[int, int] | None = None,
        now_utc: datetime,
        tz_name: str,
    ) -> None:
        self._deps = deps
        self._actor_id = owner_user_id
        self._org_powers: dict[int, frozenset[str]] = {
            oid: frozenset(powers) for oid, powers in org_powers.items()
        }
        self._org_names: dict[int, str] = dict(org_names or {})
        self._org_contexts: dict[int, OrganizerOrgContext] = dict(org_contexts or {})
        self._allowed_org_ids: frozenset[int] = frozenset(self._org_powers.keys())
        self._known_activity_orgs: dict[int, int] = dict(known_activity_orgs or {})
        self._now_utc = now_utc
        self._tz_name = tz_name
        self._scheduler_slice1_enabled = deps.settings.scheduler_slice1_enabled
        self.fetched_activities: dict[int, OrganizerActivityDetail] = {}
        self.fetched_facts_versions: dict[int, str] = {}
        self.fetched_scheduled_actions: dict[str, ScheduledActionSummaryOut] = {}
        self.last_validated_actions: list[dict[str, Any]] | None = None
        self.student_searches: dict[str, list[StudentSearchItem]] = {}

    @property
    def org_powers(self) -> dict[int, frozenset[str]]:
        return dict(self._org_powers)

    @property
    def org_names(self) -> dict[int, str]:
        return dict(self._org_names)

    @property
    def org_contexts(self) -> dict[int, OrganizerOrgContext]:
        return dict(self._org_contexts)

    def _has_power(self, org_id: int, power: str) -> bool:
        return power in self._org_powers.get(org_id, frozenset())

    def _any_org_has_power(self, power: str) -> bool:
        return any(power in powers for powers in self._org_powers.values())

    def _can_search_students(self) -> bool:
        return any(
            bool(powers & _STUDENT_SEARCH_POWERS)
            or (oid in self._org_contexts and self._org_contexts[oid].can_manage_members)
            for oid, powers in self._org_powers.items()
        )

    def _known_org_for_activity(self, activity_id: int) -> int | None:
        cached = self.fetched_activities.get(activity_id)
        if cached is not None:
            return cached.org_id
        return self._known_activity_orgs.get(activity_id)

    async def _recheck_revocation_or_refresh(self) -> bool:
        """Return True iff full DM access is revoked; otherwise refresh live per-org powers."""
        ctx = await self._deps.core.user_context(self._actor_id, actor_id=self._actor_id)
        if ctx is None or not ctx.eligible or not ctx.organizations:
            return True
        self._org_powers = {o.org_id: frozenset(o.powers) for o in ctx.organizations}
        self._org_names = {o.org_id: o.name for o in ctx.organizations}
        self._org_contexts = {o.org_id: o for o in ctx.organizations}
        self._allowed_org_ids = frozenset(self._org_powers.keys())
        self.fetched_activities = {
            aid: det
            for aid, det in self.fetched_activities.items()
            if self._has_power(det.org_id, "activity.read_internal")
        }
        return False

    def tool_permission_error(
        self,
        tool_name: str,
        *,
        org_id: int | None = None,
        activity_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Return a structured refusal dict when the caller lacks power for a read tool."""
        if tool_name == "list_org_activities":
            if org_id is None or org_id not in self._allowed_org_ids:
                return {
                    "error": "permission_denied",
                    "missing_powers": ["activity.read_internal"],
                    "message": (
                        f"You are not authorized for organization {org_id}. "
                        "Please ask your organization President if you need access."
                    ),
                }
            if not self._has_power(org_id, "activity.read_internal"):
                return {
                    "error": "permission_denied",
                    "missing_powers": ["activity.read_internal"],
                    "message": _format_missing_powers_reply(
                        ["activity.read_internal"],
                        org_name=self._org_names.get(org_id),
                    ),
                }
            return None

        if tool_name == "get_activity_detail":
            if not self._any_org_has_power("activity.read_internal"):
                return {
                    "error": "permission_denied",
                    "missing_powers": ["activity.read_internal"],
                    "message": _format_missing_powers_reply(["activity.read_internal"]),
                }
            if activity_id is not None:
                known_org = self._known_org_for_activity(activity_id)
                if known_org is not None and not self._has_power(
                    known_org, "activity.read_internal"
                ):
                    return {
                        "error": "permission_denied",
                        "missing_powers": ["activity.read_internal"],
                        "message": _format_missing_powers_reply(
                            ["activity.read_internal"],
                            org_name=self._org_names.get(known_org),
                        ),
                    }
            return None

        if tool_name == "get_activity_attendance_report":
            if not self._any_org_has_power("attendance.read_stats"):
                return {
                    "error": "permission_denied",
                    "missing_powers": ["attendance.read_stats"],
                    "message": _format_missing_powers_reply(["attendance.read_stats"]),
                }
            if activity_id is not None:
                known_org = self._known_org_for_activity(activity_id)
                if known_org is not None and not self._has_power(
                    known_org, "attendance.read_stats"
                ):
                    return {
                        "error": "permission_denied",
                        "missing_powers": ["attendance.read_stats"],
                        "message": _format_missing_powers_reply(
                            ["attendance.read_stats"],
                            org_name=self._org_names.get(known_org),
                        ),
                    }
            return None

        if tool_name == "get_org_attendance_report":
            if org_id is None or org_id not in self._allowed_org_ids:
                return {
                    "error": "permission_denied",
                    "missing_powers": ["attendance.read_stats"],
                    "message": (
                        f"You are not authorized for organization {org_id}. "
                        "Please ask your organization President if you need access."
                    ),
                }
            if not self._has_power(org_id, "attendance.read_stats"):
                return {
                    "error": "permission_denied",
                    "missing_powers": ["attendance.read_stats"],
                    "message": _format_missing_powers_reply(
                        ["attendance.read_stats"],
                        org_name=self._org_names.get(org_id),
                    ),
                }
            return None

        if tool_name == "search_students":
            if not self._can_search_students():
                return {
                    "error": "permission_denied",
                    "missing_powers": sorted(_STUDENT_SEARCH_POWERS),
                    "message": (
                        "You don't have volunteer.manage or registration.review permission to "
                        "search students. Please ask your organization President if you need "
                        "access."
                    ),
                }
            return None

        if tool_name in ("list_org_groups", "list_org_escalations", "list_group_knowledge"):
            if org_id is None or org_id not in self._allowed_org_ids:
                return {
                    "error": "permission_denied",
                    "missing_powers": ["activity.read_internal"],
                    "message": (
                        f"You are not authorized for organization {org_id}. "
                        "Please ask your organization President if you need access."
                    ),
                }
            if not self._has_power(org_id, "activity.read_internal"):
                return {
                    "error": "permission_denied",
                    "missing_powers": ["activity.read_internal"],
                    "message": _format_missing_powers_reply(
                        ["activity.read_internal"],
                        org_name=self._org_names.get(org_id),
                    ),
                }
            return None

        if tool_name in ("list_org_members", "get_org_power_audit"):
            if org_id is None or org_id not in self._allowed_org_ids:
                return {
                    "error": "permission_denied",
                    "missing_powers": [GOVERNANCE_MANAGE_MEMBERS],
                    "message": (
                        f"You are not authorized for organization {org_id}. "
                        "Please ask your organization President if you need access."
                    ),
                }
            if not _can_view_org_team(self._org_contexts.get(org_id)):
                return {
                    "error": "permission_denied",
                    "missing_powers": [GOVERNANCE_MANAGE_MEMBERS],
                    "message": (
                        "Viewing the organization team and power audit requires President, "
                        "Acting President, or org-owning Admin access."
                    ),
                }
            return None

        if tool_name == "get_power_catalog":
            if not self._allowed_org_ids:
                return {
                    "error": "permission_denied",
                    "missing_powers": ["personal_assistant.use"],
                    "message": ACCESS_REVOKED_BODY,
                }
            return None

        if tool_name in ("list_scheduled_actions", "get_scheduled_action"):
            if not self._scheduler_slice1_enabled:
                return {
                    "error": "feature_disabled",
                    "message": "Scheduled actions are not enabled yet.",
                }
            if org_id is None or org_id not in self._allowed_org_ids:
                return {
                    "error": "permission_denied",
                    "missing_powers": ["activity.read_internal"],
                    "message": (
                        f"You are not authorized for organization {org_id}. "
                        "Please ask your organization President if you need access."
                    ),
                }
            if not self._has_power(org_id, "activity.read_internal"):
                return {
                    "error": "permission_denied",
                    "missing_powers": ["activity.read_internal"],
                    "message": _format_missing_powers_reply(
                        ["activity.read_internal"],
                        org_name=self._org_names.get(org_id),
                    ),
                }
            return None

        return None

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
        if not self._has_power(org_id, "activity.read_internal"):
            return OrgActivitiesList(org_id=org_id, activities=[])
        try:
            result = await self._deps.core.list_org_activities(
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
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return OrgActivitiesList(org_id=org_id, activities=[])
        for item in result.activities:
            self._known_activity_orgs[item.id] = item.org_id
        return result

    async def get_activity_detail(self, activity_id: int) -> OrganizerActivityDetail | None:
        if not self._any_org_has_power("activity.read_internal"):
            return None
        cached = self.fetched_activities.get(activity_id)
        if cached is not None and not self._has_power(cached.org_id, "activity.read_internal"):
            self.fetched_activities.pop(activity_id, None)
            return None
        known_org = self._known_activity_orgs.get(activity_id)
        if known_org is not None and not self._has_power(known_org, "activity.read_internal"):
            return None
        try:
            detail = await self._deps.core.organizer_activity(activity_id, actor_id=self._actor_id)
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            self.fetched_activities.pop(activity_id, None)
            return None
        if detail is not None:
            self._known_activity_orgs[detail.id] = detail.org_id
            if not self._has_power(detail.org_id, "activity.read_internal"):
                self.fetched_activities.pop(detail.id, None)
                return None
            self.fetched_activities[detail.id] = detail
            if detail.facts_version:
                self.fetched_facts_versions[detail.id] = detail.facts_version
        return detail

    async def get_activity_attendance_report(
        self,
        activity_id: int,
        *,
        session_id: int | None = None,
        session_date: date | None = None,
        include_unscanned_window_id: int | None = None,
    ) -> ActivityAttendanceReport | None:
        if not self._any_org_has_power("attendance.read_stats"):
            return None
        known_org = self._known_org_for_activity(activity_id)
        if known_org is not None and not self._has_power(known_org, "attendance.read_stats"):
            return None
        try:
            report = await self._deps.core.activity_attendance_report(
                activity_id,
                actor_id=self._actor_id,
                session_id=session_id,
                session_date=session_date,
                include_unscanned_window_id=include_unscanned_window_id,
            )
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return None
        if report is not None:
            self._known_activity_orgs[report.activity_id] = report.org_id
            if not self._has_power(report.org_id, "attendance.read_stats"):
                return None
        return report

    async def get_org_attendance_report(
        self,
        org_id: int,
        *,
        session_date: date | None = None,
        activity_ids: Sequence[int] | None = None,
    ) -> OrgAttendanceReport:
        if not self._has_power(org_id, "attendance.read_stats"):
            return OrgAttendanceReport(org_id=org_id, session_date=session_date, reports=[])
        try:
            result = await self._deps.core.org_attendance_report(
                org_id,
                actor_id=self._actor_id,
                session_date=session_date,
                activity_ids=activity_ids,
            )
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return OrgAttendanceReport(org_id=org_id, session_date=session_date, reports=[])
        filtered_reports: list[ActivityAttendanceReport] = []
        for rep in result.reports:
            self._known_activity_orgs[rep.activity_id] = rep.org_id
            if self._has_power(rep.org_id, "attendance.read_stats"):
                filtered_reports.append(rep)
        if len(filtered_reports) != len(result.reports):
            return result.model_copy(update={"reports": filtered_reports})
        return result

    async def search_students(self, query: str, *, limit: int = 10) -> StudentSearchResult:
        if not self._can_search_students():
            return StudentSearchResult(query=query.strip(), results=[], total=0)
        try:
            res = await self._deps.core.search_students(query, actor_id=self._actor_id, limit=limit)
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return StudentSearchResult(query=query.strip(), results=[], total=0)
        self.student_searches[query.strip()] = list(res.results)
        return res

    async def list_org_groups(self, org_id: int, *, limit: int = 25) -> OrgGroupsListOut:
        if not self._has_power(org_id, "activity.read_internal"):
            return OrgGroupsListOut(org_id=org_id, groups=[])
        try:
            return await self._deps.core.list_org_groups(
                org_id,
                actor_id=self._actor_id,
                limit=limit,
            )
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return OrgGroupsListOut(org_id=org_id, groups=[])

    async def list_org_escalations(
        self,
        org_id: int,
        *,
        group_id: str | None = None,
        status: Literal["open", "closed", "all"] = "open",
    ) -> dict[str, Any]:
        groups_resp = await self.list_org_groups(org_id, limit=50)
        authorized_groups = {g.group_id: g for g in groups_resp.groups if g.can_manage_assistant}
        if group_id is not None:
            cleaned_gid = group_id.strip()
            if cleaned_gid not in authorized_groups:
                return {
                    "org_id": org_id,
                    "authorized_group_ids": sorted(authorized_groups.keys()),
                    "questions": [],
                    "conflicts": [],
                    "note": "Requested group is not an authorized assistant-enabled org group.",
                }
            target_gids = [cleaned_gid]
        else:
            target_gids = sorted(authorized_groups.keys())

        if not target_gids:
            return {
                "org_id": org_id,
                "authorized_group_ids": [],
                "questions": [],
                "conflicts": [],
            }

        org_str = f"org-{org_id}"
        async with self._deps.session_factory() as session:
            escs = await list_escalations_for_groups(session, target_gids, status=status, limit=100)
            referenced_ids = list(
                dict.fromkeys(
                    iid for esc in escs if esc.kind == "conflict" for iid in esc.knowledge_item_ids
                )
            )
            items_by_id: dict[int, KnowledgeItem] = {}
            if referenced_ids:
                rows = (
                    await session.execute(
                        select(KnowledgeItem).where(
                            KnowledgeItem.id.in_(referenced_ids),
                            KnowledgeItem.org_id == org_str,
                        )
                    )
                ).scalars()
                items_by_id = {item.id: item for item in rows.all()}

        questions_out: list[dict[str, Any]] = []
        conflicts_out: list[dict[str, Any]] = []
        for esc in escs:
            g_meta = authorized_groups[esc.group_id]
            if esc.kind == "question":
                questions_out.append(
                    {
                        "id": esc.id,
                        "group_id": esc.group_id,
                        "conversation_id": g_meta.conversation_id,
                        "group_name": g_meta.name,
                        "status": esc.status,
                        "topic": esc.topic,
                        "message_seq": esc.message_seq,
                        "activity_id": esc.activity_id,
                        "created_at": esc.created_at.isoformat(),
                    }
                )
            else:
                conf_items: list[dict[str, Any]] = []
                for iid in esc.knowledge_item_ids:
                    item = items_by_id.get(iid)
                    if item is None:
                        continue
                    is_local = item.group_id == esc.group_id
                    conf_items.append(
                        {
                            "id": item.id,
                            "group_id": item.group_id,
                            "is_local": is_local,
                            "topic": item.topic,
                            "statement": item.statement,
                            "status": item.status,
                            "is_active": (item.superseded_by is None and item.removed_at is None),
                            "source_message_id": (
                                str(item.source_message_id)
                                if is_local and item.source_message_id is not None
                                else None
                            ),
                        }
                    )
                conflicts_out.append(
                    {
                        "id": esc.id,
                        "group_id": esc.group_id,
                        "conversation_id": g_meta.conversation_id,
                        "group_name": g_meta.name,
                        "conflict_type": (
                            "leader_vs_core" if is_core_conflict(esc) else "leader_vs_leader"
                        ),
                        "status": esc.status,
                        "topic": esc.topic,
                        "activity_id": esc.activity_id,
                        "conflict_details": esc.conflict_details,
                        "items": conf_items,
                        "created_at": esc.created_at.isoformat(),
                    }
                )
        return {
            "org_id": org_id,
            "authorized_group_ids": target_gids,
            "questions": questions_out,
            "conflicts": conflicts_out,
        }

    async def list_group_knowledge(
        self,
        org_id: int,
        *,
        group_id: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]:
        groups_resp = await self.list_org_groups(org_id, limit=50)
        authorized_groups = {g.group_id: g for g in groups_resp.groups if g.can_manage_assistant}
        if group_id is not None:
            cleaned_gid = group_id.strip()
            if cleaned_gid not in authorized_groups:
                return {
                    "org_id": org_id,
                    "authorized_group_ids": sorted(authorized_groups.keys()),
                    "items": [],
                    "note": "Requested group is not an authorized assistant-enabled org group.",
                }
            target_gids = [cleaned_gid]
        else:
            target_gids = sorted(authorized_groups.keys())

        if not target_gids:
            return {
                "org_id": org_id,
                "authorized_group_ids": [],
                "items": [],
            }

        async with self._deps.session_factory() as session:
            items = await active_items_for_groups(session, target_gids, q=q, limit=100)

        return {
            "org_id": org_id,
            "authorized_group_ids": target_gids,
            "items": [
                {
                    "id": item.id,
                    "group_id": item.group_id,
                    "conversation_id": authorized_groups[item.group_id].conversation_id,
                    "group_name": authorized_groups[item.group_id].name,
                    "activity_id": item.activity_id,
                    "topic": item.topic,
                    "statement": item.statement,
                    "status": item.status,
                    "source_kind": item.source_kind,
                    "stated_at": item.stated_at.isoformat(),
                }
                for item in items
                if item.group_id in authorized_groups
            ],
        }

    async def list_org_members(self, org_id: int) -> OrgMemberListOut:
        if not _can_view_org_team(self._org_contexts.get(org_id)):
            return OrgMemberListOut(
                org_id=org_id,
                can_manage_members=False,
                president=None,
                acting_presidents=[],
                members=[],
            )
        try:
            return await self._deps.core.list_org_members(org_id, actor_id=self._actor_id)
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return OrgMemberListOut(
                org_id=org_id,
                can_manage_members=False,
                president=None,
                acting_presidents=[],
                members=[],
            )

    async def get_org_power_audit(
        self,
        org_id: int,
        *,
        student_id: int | None = None,
        limit: int = 20,
    ) -> OrgPowerAuditOut:
        if not _can_view_org_team(self._org_contexts.get(org_id)):
            return OrgPowerAuditOut(org_id=org_id, entries=[])
        try:
            return await self._deps.core.get_org_power_audit(
                org_id,
                actor_id=self._actor_id,
                student_id=student_id,
                limit=limit,
            )
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return OrgPowerAuditOut(org_id=org_id, entries=[])

    async def get_power_catalog(self) -> PowerCatalogOut:
        if not self._allowed_org_ids:
            return PowerCatalogOut(powers=[], presets=[])
        try:
            return await self._deps.core.get_power_catalog(actor_id=self._actor_id)
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return PowerCatalogOut(powers=[], presets=[])

    async def list_scheduled_actions(
        self,
        org_id: int,
        *,
        status: str | None = None,
        activity_id: int | None = None,
        limit: int = 50,
    ) -> ScheduledActionsListOut:
        if not self._scheduler_slice1_enabled or not self._has_power(
            org_id, "activity.read_internal"
        ):
            return ScheduledActionsListOut(items=[], total=0)
        try:
            res = await self._deps.core.list_scheduled_actions(
                org_id,
                actor_id=self._actor_id,
                status=status,
                activity_id=activity_id,
                limit=limit,
            )
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return ScheduledActionsListOut(items=[], total=0)
        for item in res.items:
            self.fetched_scheduled_actions[_canonical_uuid_or_raw(item.id)] = item
        return res

    async def get_scheduled_action(
        self,
        org_id: int,
        scheduled_action_id: str,
    ) -> ScheduledActionDetailOut | None:
        if not self._scheduler_slice1_enabled or not self._has_power(
            org_id, "activity.read_internal"
        ):
            return None
        try:
            detail = await self._deps.core.get_scheduled_action(
                org_id,
                scheduled_action_id,
                actor_id=self._actor_id,
            )
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            return None
        if detail is not None:
            self.fetched_scheduled_actions[_canonical_uuid_or_raw(detail.id)] = detail
        return detail

    @property
    def scheduled_action_types(self) -> dict[str, str]:
        return {sid: sa.action_type for sid, sa in self.fetched_scheduled_actions.items()}

    @property
    def schedule_parent_map(self) -> dict[str, str | None]:
        return {
            sid: sa.depends_on_schedule_id for sid, sa in self.fetched_scheduled_actions.items()
        }

    async def prefetch_scheduled_actions_for(
        self,
        org_id: int,
        actions: Sequence[V2Action | Mapping[str, Any]],
    ) -> None:
        """Fetch live scheduled-action metadata for any uncached management target IDs."""
        if not self._scheduler_slice1_enabled or not self._has_power(
            org_id, "activity.read_internal"
        ):
            return
        seen: set[str] = set()
        for act in actions:
            atype = act.get("type") if isinstance(act, Mapping) else act.type
            if atype not in SCHEDULE_MANAGEMENT_ACTION_TYPES:
                continue
            sid = (
                act.get("scheduled_action_id")
                if isinstance(act, Mapping)
                else getattr(act, "scheduled_action_id", None)
            )
            if not isinstance(sid, str) or not sid.strip():
                continue
            cleaned = _canonical_uuid_or_raw(sid)
            if cleaned in self.fetched_scheduled_actions or cleaned in seen:
                continue
            seen.add(cleaned)
            try:
                await self.get_scheduled_action(org_id, cleaned)
            except (ValueError, CoreUnavailable, CoreContractError):
                continue

    async def _enrich_trigger_dict(
        self,
        org_id: int,
        trigger: Mapping[str, Any],
    ) -> dict[str, Any]:
        out = dict(trigger)
        if out.get("type") == "relative_to_event" and not out.get("expected_resolved_run_at"):
            aid = out.get("activity_id")
            if isinstance(aid, int) and not isinstance(aid, bool):
                detail = self.fetched_activities.get(aid)
                if detail is None and self._has_power(org_id, "activity.read_internal"):
                    try:
                        detail = await self.get_activity_detail(aid)
                    except (CoreUnavailable, CoreContractError):
                        detail = None
                if detail is not None:
                    resolved = _resolve_relative_anchor_utc(detail, out)
                    if resolved is not None:
                        out["expected_resolved_run_at"] = resolved.strftime("%Y-%m-%dT%H:%M:%SZ")
        return out

    async def _enrich_schedulable_inner_dict(
        self,
        org_id: int,
        inner: Mapping[str, Any],
    ) -> dict[str, Any]:
        out = dict(inner)
        itype = out.get("type")
        if itype == "post_group_notice":
            laid = out.get("linked_activity_id")
            if (
                isinstance(laid, int)
                and not isinstance(laid, bool)
                and not out.get("expected_facts_version")
            ):
                fv = self.fetched_facts_versions.get(laid)
                if fv is None:
                    detail = self.fetched_activities.get(laid)
                    if detail is None and self._has_power(org_id, "activity.read_internal"):
                        try:
                            detail = await self.get_activity_detail(laid)
                        except (CoreUnavailable, CoreContractError):
                            detail = None
                    if detail is not None and detail.facts_version:
                        fv = detail.facts_version
                if fv is not None:
                    out["expected_facts_version"] = fv
        elif itype in VERSIONED_SCHEDULE_ACTION_TYPES and not out.get("expected_version"):
            aid = out.get("activity_id")
            if isinstance(aid, int) and not isinstance(aid, bool):
                detail = self.fetched_activities.get(aid)
                if detail is None and self._has_power(org_id, "activity.read_internal"):
                    try:
                        detail = await self.get_activity_detail(aid)
                    except (CoreUnavailable, CoreContractError):
                        detail = None
                if detail is not None:
                    out["expected_version"] = detail.version
        return out

    async def enrich_scheduler_draft_actions(
        self,
        org_id: int,
        actions: Sequence[V2Action | dict[str, Any]],
    ) -> list[V2Action | dict[str, Any]]:
        """Populate missing C7/optimistic fields on raw scheduler drafts from fetched Core data."""
        await self.prefetch_scheduled_actions_for(org_id, actions)
        enriched: list[V2Action | dict[str, Any]] = []
        for raw in actions:
            if not isinstance(raw, dict):
                enriched.append(raw)
                continue
            item = dict(raw)
            atype = item.get("type")
            if atype == "schedule_action":
                if isinstance(item.get("trigger"), Mapping):
                    item["trigger"] = await self._enrich_trigger_dict(org_id, item["trigger"])
                if isinstance(item.get("action"), Mapping):
                    item["action"] = await self._enrich_schedulable_inner_dict(
                        org_id, item["action"]
                    )
            elif atype in SCHEDULE_MANAGEMENT_ACTION_TYPES:
                sid = item.get("scheduled_action_id")
                if isinstance(sid, str) and not item.get("expected_edit_rev"):
                    cached_sa = self.fetched_scheduled_actions.get(_canonical_uuid_or_raw(sid))
                    if cached_sa is not None:
                        item["expected_edit_rev"] = cached_sa.edit_rev
                if isinstance(item.get("trigger"), Mapping):
                    item["trigger"] = await self._enrich_trigger_dict(org_id, item["trigger"])
            elif atype == "submit_president_request" and isinstance(
                item.get("requested_action"), Mapping
            ):
                req_inner = dict(item["requested_action"])
                if req_inner.get("type") == "schedule_action":
                    if isinstance(req_inner.get("trigger"), Mapping):
                        req_inner["trigger"] = await self._enrich_trigger_dict(
                            org_id, req_inner["trigger"]
                        )
                    if isinstance(req_inner.get("action"), Mapping):
                        req_inner["action"] = await self._enrich_schedulable_inner_dict(
                            org_id, req_inner["action"]
                        )
                    item["requested_action"] = req_inner
            enriched.append(item)
        return enriched

    async def validate_proposal(
        self,
        org_id: int,
        actions: Sequence[V2Action | dict[str, Any]],
    ) -> ValidateProposalResult:
        self.last_validated_actions = None
        if not self._scheduler_slice1_enabled and _contains_scheduler_action(actions):
            return ValidateProposalResult(
                valid=False,
                errors=[
                    ProposalValidationErrorItem(
                        action_index=0,
                        code="feature_disabled",
                        message="Scheduled actions are not enabled yet.",
                    )
                ],
            )
        if org_id not in self._allowed_org_ids:
            return ValidateProposalResult(
                valid=False,
                errors=[
                    ProposalValidationErrorItem(
                        action_index=0,
                        code="org_not_authorized",
                        message=(
                            f"You are not authorized for organization {org_id}. "
                            "Please ask your organization President if you need access."
                        ),
                    )
                ],
            )
        prepared_actions = await self.enrich_scheduler_draft_actions(org_id, actions)
        typed_actions, canonical_actions = canonicalize_v2_actions(
            prepared_actions,
            schedule_parent_map=self.schedule_parent_map,
        )
        self.last_validated_actions = canonical_actions
        granted = self._org_powers.get(org_id, frozenset())
        org_ctx = self._org_contexts.get(org_id)
        sched_types = self.scheduled_action_types
        missing = _find_missing_action_powers(
            typed_actions,
            granted,
            org_context=org_ctx,
            scheduled_action_types=sched_types,
        )
        if missing:
            org_name = self._org_names.get(org_id)
            org_clause = f" for {org_name}" if org_name else ""
            return ValidateProposalResult(
                valid=False,
                errors=[
                    ProposalValidationErrorItem(
                        action_index=idx,
                        code="missing_power",
                        message=(
                            f"Missing required power '{req_power}'{org_clause} for {action_type}. "
                            "Please ask your organization President if you need access."
                        ),
                    )
                    for idx, action_type, req_power in missing
                ],
            )
        try:
            result = await self._deps.core.validate_proposal(
                org_id,
                canonical_actions,
                actor_id=self._actor_id,
            )
        except CorePermissionDenied:
            if await self._recheck_revocation_or_refresh():
                raise
            refreshed_granted = self._org_powers.get(org_id, frozenset())
            refreshed_ctx = self._org_contexts.get(org_id)
            refreshed_missing = _find_missing_action_powers(
                typed_actions,
                refreshed_granted,
                org_context=refreshed_ctx,
                scheduled_action_types=sched_types,
            )
            if refreshed_missing:
                org_name = self._org_names.get(org_id)
                org_clause = f" for {org_name}" if org_name else ""
                return ValidateProposalResult(
                    valid=False,
                    errors=[
                        ProposalValidationErrorItem(
                            action_index=idx,
                            code="missing_power",
                            message=(
                                f"Missing required power '{req_power}'{org_clause} for "
                                f"{action_type}. Please ask your organization President if you "
                                "need access."
                            ),
                        )
                        for idx, action_type, req_power in refreshed_missing
                    ],
                )
            return ValidateProposalResult(
                valid=False,
                errors=[
                    ProposalValidationErrorItem(
                        action_index=0,
                        code="permission_denied",
                        message=(
                            "You don't have organizer permission for that activity or action. "
                            "Please ask your organization President if you need access."
                        ),
                    )
                ],
            )
        for raw_aid, fv in result.expected_facts_versions.items():
            if raw_aid.isdigit() and fv:
                self.fetched_facts_versions[int(raw_aid)] = fv
        for h_act in result.hydrated_entities.activities:
            if h_act.facts_version:
                self.fetched_facts_versions[h_act.id] = h_act.facts_version
        return _clamp_drafter_validation(result, typed_actions, granted)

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
        raw_inner = action.get("action")
        target: dict[str, Any] = (
            raw_inner
            if action.get("type") == "schedule_action" and isinstance(raw_inner, dict)
            else action
        )
        if target.get("type") == "assign_session_volunteers":
            for sid in target.get("student_ids") or []:
                if isinstance(sid, int):
                    ids.add(sid)
        elif isinstance(target.get("student_id"), int):
            ids.add(target["student_id"])
    return frozenset(ids)


_MAX_PREFETCH_ORGS = 5


async def _prefetch_today_activities(
    deps: Deps,
    *,
    actor_id: str,
    organizations: Sequence[OrganizerOrgContext],
    now_utc: datetime,
    tz_name: str,
) -> tuple[list[ActivityAttendanceReport], OrganizerContext | None]:
    """Best-effort prefetch of today's live/scheduled activities for implicit session context.

    Returns `(reports, refreshed_org_ctx)`. Raises `CorePermissionDenied` if a prefetch 403
    reveals that full Personal Assistant access was revoked mid-turn; downgrades partial
    per-org/per-power 403s by returning the refreshed `OrganizerContext`.
    """
    eligible_orgs = [o for o in organizations if "attendance.read_stats" in o.powers][
        :_MAX_PREFETCH_ORGS
    ]
    if not eligible_orgs:
        return [], None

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
    refreshed_ctx: OrganizerContext | None = None
    refreshed_powers: dict[int, frozenset[str]] | None = None

    for org in eligible_orgs:
        if refreshed_powers is not None and (
            "attendance.read_stats" not in refreshed_powers.get(org.org_id, frozenset())
        ):
            continue
        for target_date in dates_to_query:
            try:
                org_report = await deps.core.org_attendance_report(
                    org.org_id,
                    actor_id=actor_id,
                    session_date=target_date,
                )
            except (CoreUnavailable, CoreContractError) as exc:
                logger.warning(
                    "personal_dm_today_prefetch_failed org_id=%s date=%s error=%s",
                    org.org_id,
                    target_date.isoformat(),
                    exc,
                )
                continue
            except CorePermissionDenied:
                recheck = await deps.core.user_context(actor_id, actor_id=actor_id)
                if recheck is None or not recheck.eligible or not recheck.organizations:
                    raise
                refreshed_ctx = recheck
                refreshed_powers = {o.org_id: frozenset(o.powers) for o in recheck.organizations}
                logger.info(
                    "personal_dm_today_prefetch_permission_denied org_id=%s",
                    org.org_id,
                )
                break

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

    if refreshed_powers is not None:
        merged_reports = {
            aid: rep
            for aid, rep in merged_reports.items()
            if "attendance.read_stats" in refreshed_powers.get(rep.org_id, frozenset())
        }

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
    return results, refreshed_ctx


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
        logger.info("personal_dm_agent_credential_revoked")
    finally:
        # Drop any cached agent token once full DM access is revoked so subsequent
        # turns/intake cannot keep reusing a stale token before TTL expiry.
        deps.tokens.invalidate(dm.agent_sub)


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
    org_powers: dict[int, frozenset[str]] = {
        o.org_id: frozenset(o.powers) for o in org_ctx.organizations
    }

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
                    user_edited_paths=list(parse_revision_edit_meta(rev).user_edited_paths),
                )

    # 3b. Best-effort prefetch of today's live/scheduled activities (ZERO DB TX open!)
    try:
        today_activities, refreshed_org_ctx = await _prefetch_today_activities(
            deps,
            actor_id=dm.user_id,
            organizations=org_ctx.organizations,
            now_utc=now,
            tz_name=tz_name,
        )
    except CorePermissionDenied:
        await _send_revoked_reply(deps, dm, client_key=client_key, reply_to_seq=last_msg.seq)
        return

    if refreshed_org_ctx is not None:
        org_ctx = refreshed_org_ctx
        orgs_by_id = {o.org_id: o for o in org_ctx.organizations}
        org_powers = {o.org_id: frozenset(o.powers) for o in org_ctx.organizations}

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
        org_powers=org_powers,
        org_names={o.org_id: o.name for o in org_ctx.organizations},
        org_contexts={o.org_id: o for o in org_ctx.organizations},
        known_activity_orgs={rep.activity_id: rep.org_id for rep in today_activities},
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
        orgs_by_id=tools.org_names,
        org_powers=tools.org_powers,
        org_contexts=tools.org_contexts,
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
    org_powers: Mapping[int, frozenset[str]],
    org_contexts: Mapping[int, OrganizerOrgContext],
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

    if not deps.settings.scheduler_slice1_enabled and _contains_scheduler_action(decision.actions):
        disabled_body = "Scheduled actions are not enabled yet."
        metadata = build_v2_reply_metadata(
            headline="Not available yet",
            body=disabled_body,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=disabled_body,
            metadata=metadata,
            reply_to_seq=reply_to_seq,
        )
        return

    try:
        await tools.prefetch_scheduled_actions_for(target_org_id, decision.actions)
    except CorePermissionDenied:
        await _send_revoked_reply(deps, dm, client_key=client_key, reply_to_seq=reply_to_seq)
        return

    # Re-read live per-org context after prefetch in case partial revocation refreshed it.
    live_org_powers = tools.org_powers
    live_org_contexts = tools.org_contexts
    target_org_name = tools.org_names.get(target_org_id, target_org_name)

    try:
        typed_actions, canonical_actions = canonicalize_v2_actions(
            decision.actions,
            schedule_parent_map=tools.schedule_parent_map,
        )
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

    # 2b. Deterministic per-power / governance pre-check BEFORE disambiguation or Core dry-run
    granted_powers = live_org_powers.get(target_org_id, frozenset())
    target_org_ctx = live_org_contexts.get(target_org_id)
    sched_types = tools.scheduled_action_types
    missing_actions = _find_missing_action_powers(
        typed_actions,
        granted_powers,
        org_context=target_org_ctx,
        scheduled_action_types=sched_types,
    )
    if missing_actions:
        denied_body = _format_missing_powers_reply(
            [req_power for _, _, req_power in missing_actions],
            org_name=target_org_name,
        )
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

    # Also guard Real President / org-owning Admin from needlessly submitting member requests.
    if (
        len(typed_actions) == 1
        and isinstance(typed_actions[0], SubmitPresidentRequestAction)
        and target_org_ctx is not None
        and target_org_ctx.can_manage_members
    ):
        already_body = (
            f"You already hold full management permissions for {target_org_name}; "
            "you can execute this directly without requesting approval."
        )
        metadata = build_v2_reply_metadata(
            headline="Already authorized",
            body=already_body,
        )
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=already_body,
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
        recheck_org_by_id = {o.org_id: o for o in recheck_ctx.organizations}
        recheck_org_ctx = recheck_org_by_id.get(target_org_id)
        recheck_powers = (
            frozenset(recheck_org_ctx.powers) if recheck_org_ctx is not None else frozenset()
        )
        recheck_missing = _find_missing_action_powers(
            typed_actions,
            recheck_powers,
            org_context=recheck_org_ctx,
            scheduled_action_types=sched_types,
        )
        if recheck_missing:
            denied_body = _format_missing_powers_reply(
                [req_power for _, _, req_power in recheck_missing],
                org_name=target_org_name,
            )
        else:
            denied_body = (
                "You don't have organizer permission for that activity or action. "
                "Please ask your organization President if you need access."
            )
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

    validation = _clamp_drafter_validation(validation, typed_actions, granted_powers)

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
    drafter_create_action = (
        typed_actions[0]
        if (
            len(typed_actions) == 1
            and isinstance(typed_actions[0], CreateActivityBundleAction)
            and "activity.publish" not in granted_powers
        )
        else None
    )

    if drafter_create_action is not None:
        # Activity Drafters lack `activity.publish`: construct title, summary, headline,
        # and card text deterministically from canonical fields so untrusted LLM prose can
        # never claim the member can publish the activity.
        final_title = det_title.strip()[:120]
        final_summary = det_summary.strip()[:200]
    else:
        final_title = (decision.title or det_title).strip()[:120]
        final_summary = (decision.summary or det_summary).strip()[:200]

    allowed_variants: list[ProposalVariant] = list(validation.allowed_variants)
    preferred_variant: ProposalVariant
    if "publish" not in allowed_variants and "draft" in allowed_variants:
        preferred_variant = "draft"
    elif decision.preferred_variant is not None and decision.preferred_variant in allowed_variants:
        preferred_variant = decision.preferred_variant
    else:
        preferred_variant = allowed_variants[0]

    if drafter_create_action is not None:
        summary_clause = f" ({final_summary})" if final_summary else ""
        card_headline = "Review draft"
        card_reply_text = (
            f"Ready to save {drafter_create_action.title} as a draft{summary_clause}. "
            "Tap Save as Draft on the card — publishing requires the activity.publish "
            "permission from your organization President."
        )
    else:
        card_headline = decision.headline or "Review proposal"
        card_reply_text = decision.reply_text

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
        headline=card_headline,
        body=card_reply_text,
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
        text=card_reply_text,
        metadata=card_metadata,
        reply_to_seq=reply_to_seq,
    )
    if posted_id is not None:
        async with deps.session_factory() as session:
            async with session.begin():
                await set_revision_posted_message(session, proposal_id, revision_num, posted_id)


async def run_personal_dm_inbound_card(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Post an independent `origin='member_request'` Proposal Card into the President's DM."""
    if lease.personal_dm_user_id is None:
        return

    raw_pid = str(lease.payload.get("proposal_id") or "")
    revision = int(lease.payload.get("revision") or 1)
    try:
        proposal_uuid = UUID(raw_pid)
    except (ValueError, TypeError):
        return

    async with deps.session_factory() as session:
        dm = (
            await session.execute(
                select(PersonalDm).where(PersonalDm.user_id == lease.personal_dm_user_id)
            )
        ).scalar_one_or_none()
        if dm is None:
            return
        proposal = (
            await session.execute(select(Proposal).where(Proposal.id == proposal_uuid))
        ).scalar_one_or_none()
        if (
            proposal is None
            or proposal.owner_user_id != dm.user_id
            or proposal.status != "pending_approval"
        ):
            return
        rev = (
            await session.execute(
                select(ProposalRevision).where(
                    ProposalRevision.proposal_id == proposal.id,
                    ProposalRevision.revision == revision,
                )
            )
        ).scalar_one_or_none()
        if rev is None or rev.posted_message_id is not None:
            return
        prop_kind = proposal.kind
        rev_title = rev.title
        rev_summary = rev.summary
        req_name = proposal.requested_by_name
        req_reason = proposal.request_reason

    requester_label = (req_name or "An organization member").strip()
    reason_clause = f' — "{req_reason.strip()}"' if req_reason and req_reason.strip() else ""
    card_text = f"{requester_label} requested: {rev_title}{reason_clause}"

    metadata = build_v2_proposal_metadata(
        headline="Member request",
        body=card_text,
        proposal_id=proposal_uuid,
        revision=revision,
        proposal_kind=prop_kind,
        summary=rev_summary,
        origin="member_request",
        requested_by_name=req_name,
    )
    client_key = f"mreq-{proposal_uuid}-r{revision}"

    msg_client = deps.messaging_for_agent(dm.agent_sub)
    posted_id: UUID | None = None
    try:
        sent = await msg_client.send(
            dm.conversation_id,
            client_key=client_key,
            text=card_text,
            reply_to_seq=None,
            metadata=metadata,
        )
        posted_id = sent.id
    except MessagingConflict:
        logger.info("personal_dm_inbound_card_already_sent")
        return
    except MessagingCursorExpired:
        deps.tokens.invalidate(dm.agent_sub)
        async with deps.session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(PersonalDm)
                    .where(PersonalDm.user_id == dm.user_id)
                    .values(needs_resync=True, updated_at=now)
                )
        logger.warning("personal_dm_inbound_card_410_resync")
        return
    except (MessagingUnavailable, CorePermissionDenied):
        deps.tokens.invalidate(dm.agent_sub)
        logger.info("personal_dm_inbound_card_delivery_unavailable")
        return

    async with deps.session_factory() as session:
        async with session.begin():
            await set_revision_posted_message(session, proposal_uuid, revision, posted_id)


async def run_personal_dm_confirmation(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Deliver a concise `metadata` v2 receipt reply in the organizer's or requester's DM."""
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
    recipient_role = str(lease.payload.get("recipient_role") or "owner")
    safe_pid = proposal_id[:36] if proposal_id else str(lease.run_id)

    if recipient_role == "requester":
        custom_headline = lease.payload.get("headline")
        if isinstance(custom_headline, str) and custom_headline.strip():
            headline = custom_headline.strip()
        elif prop_status == "executed":
            headline = "Approved by President"
        elif prop_status == "cancelled":
            headline = "Declined by President"
        else:
            headline = "Request couldn't be applied"
        raw_src_pid = lease.payload.get("source_proposal_id")
        meta_proposal_id = (
            str(raw_src_pid).strip()
            if isinstance(raw_src_pid, str) and raw_src_pid.strip()
            else None
        )
        metadata = build_v2_reply_metadata(
            headline=headline,
            body=summary,
            activity_id=activity_id,
            proposal_id=meta_proposal_id,
        )
        client_key = f"mreq-res-{safe_pid}-r{revision}-{prop_status[:4]}"
    else:
        headline = "Done" if prop_status == "executed" else "Couldn't apply"
        raw_suggestions = lease.payload.get("suggestions")
        suggestions: list[PersonalSuggestion] = []
        if isinstance(raw_suggestions, list):
            for raw_s in raw_suggestions:
                if not isinstance(raw_s, str):
                    continue
                cleaned = raw_s.strip()
                if not cleaned:
                    continue
                suggestions.append(PersonalSuggestion(label=cleaned[:80], message=cleaned[:240]))
                if len(suggestions) >= MAX_V2_SUGGESTIONS:
                    break
        metadata = build_v2_reply_metadata(
            headline=headline,
            body=summary,
            activity_id=activity_id,
            proposal_id=proposal_id or None,
            suggestions=suggestions,
        )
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


async def run_personal_dm_notification(lease: Lease, deps: Deps, *, now: datetime) -> None:
    """Deliver a Core-pushed `scheduled_action_events` alert into the organizer's Personal DM."""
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

    idempotency_key = str(lease.payload.get("idempotency_key") or f"run-{lease.run_id}")
    headline = str(lease.payload.get("headline") or "Scheduled action update").strip()
    body = str(lease.payload.get("body") or headline).strip()
    raw_aid = lease.payload.get("activity_id")
    activity_id = (
        int(raw_aid) if isinstance(raw_aid, int) and not isinstance(raw_aid, bool) else None
    )
    raw_sid = lease.payload.get("scheduled_action_id")
    scheduled_action_id = (
        str(raw_sid).strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
    )

    suggestions: list[PersonalSuggestion] = []
    raw_suggestions = lease.payload.get("suggestions")
    if isinstance(raw_suggestions, list):
        for item in raw_suggestions:
            if not isinstance(item, Mapping):
                continue
            raw_label = item.get("label")
            raw_message = item.get("message")
            if not isinstance(raw_label, str) or not isinstance(raw_message, str):
                continue
            label = raw_label.strip()
            message = raw_message.strip()
            if not label or not message:
                continue
            suggestions.append(PersonalSuggestion(label=label[:80], message=message[:240]))
            if len(suggestions) >= MAX_V2_SUGGESTIONS:
                break

    sha256_24 = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:24]
    client_key = f"sntf-{sha256_24}"
    try:
        metadata = build_v2_reply_metadata(
            headline=headline,
            body=body,
            activity_id=activity_id,
            scheduled_action_id=scheduled_action_id,
            suggestions=suggestions,
        )
    except ValueError:
        logger.warning("personal_dm_notification_invalid_payload run_id=%s", lease.run_id)
        return

    try:
        await _send_dm_message(
            deps,
            dm,
            client_key=client_key,
            text=body,
            metadata=metadata,
            reply_to_seq=None,
        )
    except MessagingCursorExpired:
        deps.tokens.invalidate(dm.agent_sub)
        async with deps.session_factory() as session:
            async with session.begin():
                await session.execute(
                    update(PersonalDm)
                    .where(PersonalDm.user_id == dm.user_id)
                    .values(needs_resync=True, updated_at=now)
                )
        logger.warning("personal_dm_notification_410_resync")
        raise PersonalDmResyncInProgressError(dm.user_id) from None
    except MessagingUnauthorized:
        deps.tokens.invalidate(dm.agent_sub)
        logger.warning("personal_dm_notification_401_retry")
        raise MessagingRetryable("messaging_unauthorized_token_refreshed") from None
    except (
        MessagingScopeDenied,
        MessagingUnavailable,
        MessagingProtocolError,
        CorePermissionDenied,
        ValueError,
    ):
        deps.tokens.invalidate(dm.agent_sub)
        logger.warning("personal_dm_notification_delivery_unavailable")
