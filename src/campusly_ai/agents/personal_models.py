"""Typed context, decision, and tool interfaces for the V2 Personal Assistant DM agent."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from campusly_ai.core.v2_models import (
    ActivityAttendanceReport,
    OrgActivitiesList,
    OrganizerActivityDetail,
    OrganizerOrgContext,
    OrgAttendanceReport,
    OrgGroupsListOut,
    OrgMemberListOut,
    OrgPowerAuditOut,
    PowerCatalogOut,
    PreSchedulerV2Action,
    ProposalStatus,
    ProposalVariant,
    ScheduledActionDetailOut,
    ScheduledActionsListOut,
    StudentSearchResult,
    V2Action,
    ValidateProposalResult,
)
from campusly_ai.messaging.models import ChatMessage


class ReportMetric(BaseModel):
    """Single formatted metric tile on a V2 report card (strictly strings; never floats)."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=60)
    value: str = Field(min_length=1, max_length=80)

    @field_validator("label", "value")
    @classmethod
    def _clean(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("metric label/value must not be blank")
        return cleaned


class PersonalSuggestion(BaseModel):
    """Quick-reply or disambiguation chip attached to a V2 Personal DM message."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=240)

    @field_validator("label", "message")
    @classmethod
    def _clean(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("suggestion label/message must not be blank")
        return cleaned


PersonalDecisionMode = Literal[
    "reply",
    "report",
    "propose",
    "revise_proposal",
    "cancel_proposal",
    "confirm_via_card",
]


class PersonalAssistantDecision(BaseModel):
    """Structured output returned by the Personal Assistant agent before deterministic gating."""

    model_config = ConfigDict(extra="forbid")

    mode: PersonalDecisionMode
    headline: str | None = Field(default=None, max_length=80)
    reply_text: str = Field(min_length=1, max_length=1000)
    org_id: int | None = Field(default=None, ge=1)
    actions: list[V2Action] = Field(default_factory=list, max_length=10)
    title: str | None = Field(default=None, max_length=120)
    summary: str | None = Field(default=None, max_length=240)
    preferred_variant: ProposalVariant | None = None
    cloned_from_activity_id: int | None = Field(default=None, ge=1)
    cloned_from_title: str | None = Field(default=None, max_length=255)
    changes_from_previous: list[str] = Field(default_factory=list, max_length=12)
    report_type: str | None = Field(default=None, max_length=40)
    metrics: list[ReportMetric] = Field(default_factory=list, max_length=8)
    activity_id: int | None = Field(default=None, ge=1)
    suggestions: list[PersonalSuggestion] = Field(default_factory=list, max_length=4)

    @field_validator("reply_text")
    @classmethod
    def _clean_reply(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("reply_text must not be blank")
        return cleaned


class PreSchedulerPersonalAssistantDecision(BaseModel):
    """Flag-OFF output schema excluding Slice 1 scheduler actions from the LLM tool schema."""

    model_config = ConfigDict(extra="forbid")

    mode: PersonalDecisionMode
    headline: str | None = Field(default=None, max_length=80)
    reply_text: str = Field(min_length=1, max_length=1000)
    org_id: int | None = Field(default=None, ge=1)
    actions: list[PreSchedulerV2Action] = Field(default_factory=list, max_length=10)
    title: str | None = Field(default=None, max_length=120)
    summary: str | None = Field(default=None, max_length=240)
    preferred_variant: ProposalVariant | None = None
    cloned_from_activity_id: int | None = Field(default=None, ge=1)
    cloned_from_title: str | None = Field(default=None, max_length=255)
    changes_from_previous: list[str] = Field(default_factory=list, max_length=12)
    report_type: str | None = Field(default=None, max_length=40)
    metrics: list[ReportMetric] = Field(default_factory=list, max_length=8)
    activity_id: int | None = Field(default=None, ge=1)
    suggestions: list[PersonalSuggestion] = Field(default_factory=list, max_length=4)

    @field_validator("reply_text")
    @classmethod
    def _clean_reply(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("reply_text must not be blank")
        return cleaned

    def to_decision(self) -> PersonalAssistantDecision:
        """Convert into canonical `PersonalAssistantDecision` preserving `model_fields_set`."""
        from campusly_ai.core.v2_models import (
            PreSchedulerSubmitPresidentRequestAction,
            SubmitPresidentRequestAction,
        )

        converted_actions: list[V2Action] = []
        for act in self.actions:
            if isinstance(act, PreSchedulerSubmitPresidentRequestAction):
                converted_actions.append(
                    SubmitPresidentRequestAction(
                        type="submit_president_request",
                        reason=act.reason,
                        requested_action=act.requested_action,
                    )
                )
            else:
                converted_actions.append(act)
        return PersonalAssistantDecision(
            mode=self.mode,
            headline=self.headline,
            reply_text=self.reply_text,
            org_id=self.org_id,
            actions=converted_actions,
            title=self.title,
            summary=self.summary,
            preferred_variant=self.preferred_variant,
            cloned_from_activity_id=self.cloned_from_activity_id,
            cloned_from_title=self.cloned_from_title,
            changes_from_previous=list(self.changes_from_previous),
            report_type=self.report_type,
            metrics=list(self.metrics),
            activity_id=self.activity_id,
            suggestions=list(self.suggestions),
        )


@dataclass(frozen=True)
class ActiveProposalView:
    """Trusted snapshot of the organizer's currently active proposal (if any)."""

    proposal_id: UUID
    org_id: int
    org_name: str
    revision: int
    status: ProposalStatus
    kind: str
    title: str
    summary: str
    allowed_variants: list[ProposalVariant]
    preferred_variant: ProposalVariant
    cloned_from_activity_id: int | None = None
    cloned_from_title: str | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    expected_versions: dict[str, str] = field(default_factory=dict)
    user_edited_paths: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PersonalDmContext:
    """Trusted input context for one Personal Assistant DM turn."""

    owner_user_id: str
    owner_name: str
    conversation_id: UUID
    default_timezone: str
    now_utc: datetime
    organizations: list[OrganizerOrgContext]
    messages: list[ChatMessage]
    recent: list[ChatMessage]
    active_proposal: ActiveProposalView | None = None
    today_activities: list[ActivityAttendanceReport] = field(default_factory=list)


class PersonalAssistantTools(Protocol):
    """Read-only & dry-run validation tool surface exposed to the Personal Assistant agent."""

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
    ) -> OrgActivitiesList: ...

    async def get_activity_detail(self, activity_id: int) -> OrganizerActivityDetail | None: ...

    async def get_activity_attendance_report(
        self,
        activity_id: int,
        *,
        session_id: int | None = None,
        session_date: date | None = None,
        include_unscanned_window_id: int | None = None,
    ) -> ActivityAttendanceReport | None: ...

    async def get_org_attendance_report(
        self,
        org_id: int,
        *,
        session_date: date | None = None,
        activity_ids: Sequence[int] | None = None,
    ) -> OrgAttendanceReport: ...

    async def search_students(self, query: str, *, limit: int = 10) -> StudentSearchResult: ...

    async def list_org_groups(self, org_id: int, *, limit: int = 25) -> OrgGroupsListOut: ...

    async def list_org_escalations(
        self,
        org_id: int,
        *,
        group_id: str | None = None,
        status: Literal["open", "closed", "all"] = "open",
    ) -> dict[str, Any]: ...

    async def list_group_knowledge(
        self,
        org_id: int,
        *,
        group_id: str | None = None,
        q: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_org_members(self, org_id: int) -> OrgMemberListOut: ...

    async def get_org_power_audit(
        self,
        org_id: int,
        *,
        student_id: int | None = None,
        limit: int = 20,
    ) -> OrgPowerAuditOut: ...

    async def get_power_catalog(self) -> PowerCatalogOut: ...

    async def list_scheduled_actions(
        self,
        org_id: int,
        *,
        status: str | None = None,
        activity_id: int | None = None,
        limit: int = 50,
    ) -> ScheduledActionsListOut: ...

    async def get_scheduled_action(
        self,
        org_id: int,
        scheduled_action_id: str,
    ) -> ScheduledActionDetailOut | None: ...

    async def validate_proposal(
        self,
        org_id: int,
        actions: Sequence[dict[str, Any]],
    ) -> ValidateProposalResult: ...

    def resolve_local_time(self, phrase: str) -> dict[str, object]: ...


@runtime_checkable
class PowerScopedPersonalTools(Protocol):
    """Optional per-power refusal check exposed by `_ScopedPersonalTools` to the gateway."""

    def tool_permission_error(
        self,
        tool_name: str,
        *,
        org_id: int | None = None,
        activity_id: int | None = None,
    ) -> dict[str, Any] | None: ...
