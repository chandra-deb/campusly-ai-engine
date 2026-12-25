"""Strict V2 Personal Assistant Pydantic DTOs (`extra="forbid"`) and canonical C7 hashing.

Aligned verbatim with `docs/contracts/core-ai-tools-v2.md`, `docs/contracts/engine-api.md` (§5),
and merged `Campusly-Core` V2-M1 (`app/schemas/ai_tools_v2.py`).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

_SIMPLE_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

ActivityTypeLiteral = Literal["GENERAL", "COMPETITION", "WORKSHOP", "SEMINAR", "VOLUNTEER"]
ActivityEntryModeLiteral = Literal["REGISTERED", "WALK_IN"]
AttendanceModeLiteral = Literal["STATIC_QR", "VOLUNTEER"]
DepartmentLiteral = Literal["CST", "IET", "AI", "EIE", "OTHERS"]
AcademicLevelLiteral = Literal["BACHELOR", "MASTER", "PHD"]
PlatformTypeLiteral = Literal["HACKERRANK", "LEETCODE", "CODEFORCES", "CODECHEF", "CUSTOM"]

ProposalVariant = Literal["publish", "draft", "execute"]
ProposalStatus = Literal[
    "pending_approval",
    "superseded",
    "executing",
    "executed",
    "cancelled",
    "failed",
    "expired",
]

_VALID_DEPARTMENTS: frozenset[str] = frozenset({"CST", "IET", "AI", "EIE", "OTHERS"})


def _ensure_utc(dt: datetime, field_name: str) -> datetime:
    if dt.tzinfo is None:
        raise ValueError(f"'{field_name}' must be timezone-aware")
    return dt.astimezone(UTC)


def _normalize_departments(values: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    for raw in values:
        val = raw.strip().upper()
        if val not in _VALID_DEPARTMENTS:
            invalid.append(raw)
            continue
        if val not in seen:
            seen.add(val)
            cleaned.append(val)
    if invalid:
        raise ValueError(
            f"Invalid department(s): {invalid}. Valid options: {sorted(_VALID_DEPARTMENTS)}"
        )
    return cleaned


def _normalize_reviewer_emails(values: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        val = raw.strip().lower()
        if not val or len(val) > 255 or not _SIMPLE_EMAIL_RE.fullmatch(val):
            raise ValueError(f"Invalid reviewer email: {raw!r}")
        if val not in seen:
            seen.add(val)
            cleaned.append(val)
    if len(cleaned) > 50:
        raise ValueError("At most 50 reviewer_emails are allowed")
    return cleaned


# ------------------------------------------------------------------
# Canonical C7 Content Hash
# ------------------------------------------------------------------


def compute_proposal_content_hash(
    *,
    proposal_id: str | UUID,
    revision: int,
    org_id: int,
    variant: str,
    actions: Sequence[dict[str, Any]],
) -> str:
    """Compute canonical SHA-256 hex digest matching `core-ai-tools-v2.md` §1 verbatim."""
    payload = {
        "proposal_id": str(proposal_id),
        "revision": int(revision),
        "org_id": int(org_id),
        "variant": variant,
        "actions": list(actions),
    }
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


# ------------------------------------------------------------------
# Questionnaire, Session & Activity Patch Models
# ------------------------------------------------------------------


class QuestionnaireQuestion(BaseModel):
    """Strict application questionnaire item aligned with Core and cams-h5."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64)
    type: Literal["text", "single_choice", "multiple_choice", "boolean", "url", "number"]
    label: str = Field(..., min_length=1, max_length=500)
    required: bool = True
    max_length: int | None = Field(default=None, ge=1, le=5000)
    options: list[str] | None = None
    min: int | float | None = None
    max: int | float | None = None

    @field_validator("id", "label")
    @classmethod
    def _non_blank(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("must not be blank")
        return trimmed

    @field_validator("min", "max", mode="before")
    @classmethod
    def _reject_bool_bounds(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("min/max must be a finite number, not a boolean")
        return value

    @model_validator(mode="after")
    def _validate_by_type(self) -> QuestionnaireQuestion:
        if self.type in ("single_choice", "multiple_choice"):
            if not self.options or not (2 <= len(self.options) <= 20):
                raise ValueError(
                    f"Question '{self.id}' of type '{self.type}' requires "
                    "2..20 distinct non-blank options"
                )
            cleaned: list[str] = []
            seen: set[str] = set()
            for opt in self.options:
                t = opt.strip()
                if not t:
                    raise ValueError(f"Question '{self.id}' options must be non-blank strings")
                if t in seen:
                    raise ValueError(f"Question '{self.id}' contains duplicate option {t!r}")
                seen.add(t)
                cleaned.append(t)
            self.options = cleaned
        elif self.options is not None:
            raise ValueError(f"Question '{self.id}' of type '{self.type}' must not specify options")

        if self.type != "text" and self.max_length is not None:
            raise ValueError(f"Question '{self.id}' of type '{self.type}' cannot set max_length")

        if self.type != "number" and (self.min is not None or self.max is not None):
            raise ValueError(f"Question '{self.id}' of type '{self.type}' cannot set min/max")

        for bound_name, bound_val in (("min", self.min), ("max", self.max)):
            if bound_val is not None:
                if isinstance(bound_val, bool) or not math.isfinite(float(bound_val)):
                    raise ValueError(f"Question '{self.id}' {bound_name} must be a finite number")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(f"Question '{self.id}' min cannot exceed max")

        return self


def validate_questionnaire_schema(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize a V2 questionnaire schema (`{}` or `{'questions': [...]}`)."""
    if raw is None or raw == {}:
        return {}
    extra_keys = set(raw.keys()) - {"questions"}
    if extra_keys:
        raise ValueError(f"Unexpected questionnaire_schema key(s): {sorted(extra_keys)}")
    raw_questions = raw.get("questions")
    if raw_questions is None:
        return {}
    if not isinstance(raw_questions, list):
        raise ValueError("questionnaire_schema.questions must be a list")
    if len(raw_questions) > 50:
        raise ValueError("questionnaire_schema may contain at most 50 questions")
    if not raw_questions:
        return {}

    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw_questions:
        q = QuestionnaireQuestion.model_validate(item)
        if q.id in seen_ids:
            raise ValueError(f"Duplicate questionnaire question id: {q.id!r}")
        seen_ids.add(q.id)
        validated.append(q.model_dump(mode="json"))
    return {"questions": validated}


class SessionSpec(BaseModel):
    """Canonical session specification for V2 activity creation and session edits."""

    model_config = ConfigDict(extra="forbid")

    session_date: date
    start_time: datetime
    end_time: datetime
    location: str | None = Field(default=None, max_length=500)

    @field_validator("start_time")
    @classmethod
    def _val_start(cls, v: datetime) -> datetime:
        return _ensure_utc(v, "start_time")

    @field_validator("end_time")
    @classmethod
    def _val_end(cls, v: datetime) -> datetime:
        return _ensure_utc(v, "end_time")

    @field_validator("location")
    @classmethod
    def _clean_location(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return v.strip() or None

    @model_validator(mode="after")
    def _check_order(self) -> SessionSpec:
        if self.end_time <= self.start_time:
            raise ValueError("session end_time must be after start_time")
        return self


class ActivityUpdatePatch(BaseModel):
    """Strict partial update schema matching Core's `ActivityUpdateRequest` (`extra='forbid'`)."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, max_length=255)
    description: str | None = None
    category: str | None = Field(default=None, max_length=100)
    type: ActivityTypeLiteral | None = None
    entry_mode: ActivityEntryModeLiteral | None = None
    max_participants: int | None = Field(default=None, gt=0)
    has_waitlist: bool | None = None
    waitlist_max: int | None = Field(default=None, gt=0)
    registration_open: datetime | None = None
    registration_close: datetime | None = None
    priority_departments: list[str] | None = None
    priority_academic_levels: list[AcademicLevelLiteral] | None = None
    required_platform_for_competition: PlatformTypeLiteral | None = None
    requires_approval: bool | None = None
    questionnaire_schema: dict[str, Any] | None = None
    reviewer_emails: list[str] | None = None

    @field_validator("registration_open")
    @classmethod
    def _val_reg_open(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v, "registration_open") if v is not None else None

    @field_validator("registration_close")
    @classmethod
    def _val_reg_close(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v, "registration_close") if v is not None else None

    @field_validator("priority_departments")
    @classmethod
    def _val_depts(cls, v: list[str] | None) -> list[str] | None:
        return _normalize_departments(v) if v is not None else None

    @field_validator("priority_academic_levels")
    @classmethod
    def _val_levels(cls, v: list[AcademicLevelLiteral] | None) -> list[AcademicLevelLiteral] | None:
        return list(dict.fromkeys(v)) if v is not None else None

    @field_validator("reviewer_emails")
    @classmethod
    def _val_reviewers(cls, v: list[str] | None) -> list[str] | None:
        return _normalize_reviewer_emails(v) if v is not None else None

    @field_validator("questionnaire_schema")
    @classmethod
    def _val_questionnaire(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return validate_questionnaire_schema(v) if v is not None else None

    @model_validator(mode="after")
    def _validate_non_empty(self) -> ActivityUpdatePatch:
        if not self.model_fields_set:
            raise ValueError("At least one editable field must be provided")
        if "title" in self.model_fields_set:
            if self.title is None or len(self.title.strip()) < 3:
                raise ValueError("'title' must be between 3 and 255 characters")
            self.title = self.title.strip()
        for non_nullable in ("type", "entry_mode", "has_waitlist", "requires_approval"):
            if non_nullable in self.model_fields_set and getattr(self, non_nullable) is None:
                raise ValueError(f"'{non_nullable}' cannot be null")
        if "category" in self.model_fields_set and self.category is not None:
            self.category = self.category.strip() or None
        return self


# ------------------------------------------------------------------
# 12 Typed V2 Actions (`extra="forbid"`, discriminated by `type`)
# ------------------------------------------------------------------


class CreateActivityBundleAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["create_activity_bundle"]
    title: str = Field(..., min_length=3, max_length=255)
    activity_type: ActivityTypeLiteral
    description: str | None = None
    category: str | None = Field(default=None, max_length=100)
    entry_mode: ActivityEntryModeLiteral = "REGISTERED"
    max_participants: int | None = Field(default=None, gt=0)
    has_waitlist: bool = False
    waitlist_max: int | None = Field(default=None, gt=0)
    registration_open: datetime | None = None
    registration_close: datetime | None = None
    priority_departments: list[str] = Field(default_factory=list)
    priority_academic_levels: list[AcademicLevelLiteral] = Field(default_factory=list)
    required_platform_for_competition: PlatformTypeLiteral | None = None
    requires_approval: bool = False
    questionnaire_schema: dict[str, Any] = Field(default_factory=dict)
    questionnaire_questions: list[QuestionnaireQuestion] | None = None
    reviewer_emails: list[str] = Field(default_factory=list)
    sessions: list[SessionSpec] = Field(default_factory=list, max_length=20)
    create_group: bool = True
    cloned_from_activity_id: int | None = Field(default=None, ge=1)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        t = v.strip()
        if len(t) < 3:
            raise ValueError("title must be at least 3 non-whitespace characters")
        return t

    @field_validator("category")
    @classmethod
    def _clean_cat(cls, v: str | None) -> str | None:
        return v.strip() or None if v is not None else None

    @field_validator("registration_open")
    @classmethod
    def _val_open(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v, "registration_open") if v is not None else None

    @field_validator("registration_close")
    @classmethod
    def _val_close(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v, "registration_close") if v is not None else None

    @field_validator("priority_departments")
    @classmethod
    def _val_depts(cls, v: list[str]) -> list[str]:
        return _normalize_departments(v)

    @field_validator("priority_academic_levels")
    @classmethod
    def _val_levels(cls, v: list[AcademicLevelLiteral]) -> list[AcademicLevelLiteral]:
        return list(dict.fromkeys(v))

    @field_validator("reviewer_emails")
    @classmethod
    def _val_reviewers(cls, v: list[str]) -> list[str]:
        return _normalize_reviewer_emails(v)

    @model_validator(mode="after")
    def _reconcile_questionnaire(self) -> CreateActivityBundleAction:
        normalized_schema = validate_questionnaire_schema(self.questionnaire_schema)
        if self.questionnaire_questions is not None:
            q_from_list = validate_questionnaire_schema(
                {"questions": [q.model_dump(mode="json") for q in self.questionnaire_questions]}
            )
            if normalized_schema and q_from_list and normalized_schema != q_from_list:
                raise ValueError("questionnaire_schema and questionnaire_questions conflict")
            normalized_schema = q_from_list or normalized_schema
        self.questionnaire_schema = normalized_schema
        raw_qs = normalized_schema.get("questions", [])
        self.questionnaire_questions = [QuestionnaireQuestion.model_validate(q) for q in raw_qs]
        return self


class UpdateActivityAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["update_activity"]
    activity_id: int = Field(..., ge=1)
    expected_version: str = Field(..., min_length=1, max_length=64)
    patch: ActivityUpdatePatch = Field(
        description=(
            "Partial update containing ONLY the fields being changed; omit unchanged fields "
            "instead of setting them to null."
        )
    )


class PublishActivityAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["publish_activity"]
    activity_id: int = Field(..., ge=1)
    expected_version: str = Field(..., min_length=1, max_length=64)
    create_group: bool = True


class AddSessionAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["add_session"]
    activity_id: int = Field(..., ge=1)
    expected_version: str = Field(..., min_length=1, max_length=64)
    session: SessionSpec


class UpdateSessionAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["update_session"]
    activity_id: int = Field(..., ge=1)
    session_id: int = Field(..., ge=1)
    expected_version: str = Field(..., min_length=1, max_length=64)
    session: SessionSpec


class DeleteSessionAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["delete_session"]
    activity_id: int = Field(..., ge=1)
    session_id: int = Field(..., ge=1)
    expected_version: str = Field(..., min_length=1, max_length=64)


class CreateAttendanceWindowAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["create_attendance_window"]
    activity_id: int = Field(..., ge=1)
    session_id: int = Field(..., ge=1)
    attendance_mode: AttendanceModeLiteral
    is_live: bool
    duration_minutes: int | None = Field(default=None, ge=1, le=60)
    opens_at: datetime | None = None
    closes_at: datetime | None = None

    @field_validator("opens_at")
    @classmethod
    def _val_opens(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v, "opens_at") if v is not None else None

    @field_validator("closes_at")
    @classmethod
    def _val_closes(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v, "closes_at") if v is not None else None

    @model_validator(mode="after")
    def _validate_mode_times(self) -> CreateAttendanceWindowAction:
        if self.is_live:
            if self.duration_minutes is None:
                raise ValueError("duration_minutes (1..60) is required when is_live=true")
            if self.opens_at is not None or self.closes_at is not None:
                raise ValueError("opens_at/closes_at must be omitted when is_live=true")
        else:
            if self.opens_at is None or self.closes_at is None:
                raise ValueError("opens_at and closes_at are required when is_live=false")
            if self.duration_minutes is not None:
                raise ValueError("duration_minutes must be omitted when is_live=false")
            if self.closes_at <= self.opens_at:
                raise ValueError("closes_at must be after opens_at")
        return self


class ExtendAttendanceWindowAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["extend_attendance_window"]
    activity_id: int = Field(..., ge=1)
    window_id: int = Field(..., ge=1)
    additional_minutes: int = Field(..., ge=1, le=120)


class ActivateAttendanceWindowAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["activate_attendance_window"]
    activity_id: int = Field(..., ge=1)
    window_id: int = Field(..., ge=1)


class DeactivateAttendanceWindowAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["deactivate_attendance_window"]
    activity_id: int = Field(..., ge=1)
    window_id: int = Field(..., ge=1)


class AssignSessionVolunteersAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["assign_session_volunteers"]
    activity_id: int = Field(..., ge=1)
    session_id: int = Field(..., ge=1)
    student_ids: list[int] = Field(..., min_length=1, max_length=50)

    @field_validator("student_ids")
    @classmethod
    def _validate_distinct_positive(cls, values: list[int]) -> list[int]:
        seen: set[int] = set()
        for sid in values:
            if isinstance(sid, bool) or sid < 1:
                raise ValueError("student_ids must contain positive integers")
            if sid in seen:
                raise ValueError(f"Duplicate student_id {sid} in student_ids")
            seen.add(sid)
        return values


class RemoveSessionVolunteerAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["remove_session_volunteer"]
    activity_id: int = Field(..., ge=1)
    session_id: int = Field(..., ge=1)
    student_id: int = Field(..., ge=1)


V2Action = Annotated[
    CreateActivityBundleAction
    | UpdateActivityAction
    | PublishActivityAction
    | AddSessionAction
    | UpdateSessionAction
    | DeleteSessionAction
    | CreateAttendanceWindowAction
    | ExtendAttendanceWindowAction
    | ActivateAttendanceWindowAction
    | DeactivateAttendanceWindowAction
    | AssignSessionVolunteersAction
    | RemoveSessionVolunteerAction,
    Field(discriminator="type"),
]

_V2_ACTION_ADAPTER: TypeAdapter[V2Action] = TypeAdapter(V2Action)


def serialize_v2_action(action: V2Action) -> dict[str, Any]:
    """Serialize one typed V2Action to canonical JSON-compatible dict for Core & C7 hashing.

    Crucially uses `exclude_unset=True` on `UpdateActivityAction.patch` so unset fields are
    omitted rather than serialized as nulls that would violate Core's `ActivityUpdateRequest`.
    """
    if isinstance(action, UpdateActivityAction):
        return {
            "type": "update_activity",
            "activity_id": action.activity_id,
            "expected_version": action.expected_version,
            "patch": action.patch.model_dump(mode="json", exclude_unset=True),
        }
    return action.model_dump(mode="json")


def canonicalize_v2_actions(
    actions: Sequence[V2Action | dict[str, Any]],
) -> tuple[list[V2Action], list[dict[str, Any]]]:
    """Validate 1..10 actions (enforcing bundle rules) and return `(typed, canonical_dicts)`."""
    if not (1 <= len(actions) <= 10):
        raise ValueError("Proposal must contain between 1 and 10 actions")
    typed: list[V2Action] = []
    for raw in actions:
        if isinstance(raw, BaseModel):
            action = _V2_ACTION_ADAPTER.validate_python(raw)
        else:
            action = _V2_ACTION_ADAPTER.validate_python(raw)
        typed.append(action)

    has_create_bundle = any(isinstance(a, CreateActivityBundleAction) for a in typed)
    if has_create_bundle and len(typed) != 1:
        raise ValueError("create_activity_bundle must be the sole action in a proposal")

    serialized = [serialize_v2_action(a) for a in typed]
    return typed, serialized


# ------------------------------------------------------------------
# `/ai-tools/v2/*` Response DTOs (`extra="forbid"`)
# ------------------------------------------------------------------


class OrganizerOrgContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: int
    name: str
    role: Literal["PRESIDENT", "MEMBER", "ADMIN"]
    is_acting: bool
    display_title: str | None = None
    powers: list[str]


class OrganizerContext(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str
    name: str
    eligible: bool
    is_admin: bool
    default_timezone: str
    organizations: list[OrganizerOrgContext] = Field(default_factory=list)


class OrgActivityListItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    org_id: int
    title: str
    type: str
    category: str | None = None
    status: str
    entry_mode: str
    registration_mode: str
    start_date: datetime | None = None
    end_date: datetime | None = None
    max_participants: int | None = None
    registered_count: int
    session_count: int
    next_session_at: datetime | None = None
    updated_at: datetime


class OrgActivitiesList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: int
    activities: list[OrgActivityListItem] = Field(default_factory=list)


class OrganizerSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    session_number: int
    session_date: date
    start_time: datetime
    end_time: datetime
    location: str | None = None
    status: str
    window_count: int
    volunteer_count: int


class OrganizerActivityDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    org_id: int
    org_name: str
    title: str
    description: str | None = None
    category: str | None = None
    type: str
    status: str
    entry_mode: str
    registration_mode: str
    max_participants: int | None = None
    has_waitlist: bool
    waitlist_max: int | None = None
    registration_open: datetime | None = None
    registration_close: datetime | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    priority_departments: list[str] = Field(default_factory=list)
    priority_academic_levels: list[str] = Field(default_factory=list)
    required_platform_for_competition: str | None = None
    requires_approval: bool
    questionnaire_schema: dict[str, Any] = Field(default_factory=dict)
    reviewer_emails: list[str] = Field(default_factory=list)
    published_at: datetime | None = None
    updated_at: datetime
    registered_count: int
    waitlist_count: int
    pending_approval_count: int
    version: str
    sessions: list[OrganizerSession] = Field(default_factory=list)
    linked_group_conversation_id: UUID | None = None


class AttendanceCompletionStats(BaseModel):
    model_config = ConfigDict(extra="forbid")

    completed_all: int
    completed_partial: int
    completed_none: int


class AttendanceReportWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_id: int
    window_number: int
    attendance_mode: str
    opens_at: datetime
    closes_at: datetime
    is_active: bool
    is_expired: bool
    total_scanned: int
    scan_percentage: float


class AttendanceReportVolunteer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    student_id: int
    university_id: str
    name: str
    is_active: bool
    is_on_shift: bool
    total_scans: int


class AttendanceReportSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_id: int
    session_number: int
    session_date: date
    location: str | None = None
    start_time: datetime
    end_time: datetime
    status: str
    total_windows: int
    completion_stats: AttendanceCompletionStats
    windows: list[AttendanceReportWindow] = Field(default_factory=list)
    volunteers: list[AttendanceReportVolunteer] = Field(default_factory=list)


class UnscannedStudent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    student_id: int
    student_number: str
    name: str


class ActivityAttendanceReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activity_id: int
    org_id: int
    title: str
    status: str
    entry_mode: str
    total_registered: int
    sessions: list[AttendanceReportSession] = Field(default_factory=list)
    unscanned_students: list[UnscannedStudent] | None = None


class OrgAttendanceReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: int
    session_date: date | None = None
    reports: list[ActivityAttendanceReport] = Field(default_factory=list)


class StudentSearchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    student_id: int
    university_id: str
    name: str
    department: str
    year: int


class StudentSearchResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    results: list[StudentSearchItem] = Field(default_factory=list)
    total: int


class ProposalValidationErrorItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_index: int
    field: str | None = None
    code: str
    message: str


class HydratedActivity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    title: str
    status: str


class HydratedSession(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    activity_id: int
    session_number: int
    session_date: date
    start_time: datetime
    end_time: datetime
    location: str | None = None


class HydratedEntities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activities: list[HydratedActivity] = Field(default_factory=list)
    sessions: list[HydratedSession] = Field(default_factory=list)
    students: list[StudentSearchItem] = Field(default_factory=list)


class ValidateProposalResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid: bool
    allowed_variants: list[ProposalVariant] = Field(default_factory=list)
    publish_blockers: list[str] = Field(default_factory=list)
    errors: list[ProposalValidationErrorItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    expected_versions: dict[str, str] = Field(default_factory=dict)
    hydrated_entities: HydratedEntities = Field(default_factory=HydratedEntities)


# ------------------------------------------------------------------
# Core -> AI Proposal Wire Response DTOs (`engine-api.md` §5.3-5.5)
# ------------------------------------------------------------------


class ProposalClonedFromOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activity_id: int
    title: str


class ProposalDecisionSummaryOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "cancel"]
    variant: ProposalVariant | None = None
    decided_at: datetime


class ProposalExecutionResultOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str
    activity_id: int | None = None
    activity_status: str | None = None
    created_session_ids: list[int] = Field(default_factory=list)
    created_window_ids: list[int] = Field(default_factory=list)
    assigned_volunteer_student_ids: list[int] = Field(default_factory=list)
    group_conversation_id: str | None = None


class ProposalErrorOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str


class ProposalDetailOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    conversation_id: str
    org_id: int
    org_name: str
    revision: int
    status: ProposalStatus
    kind: str
    title: str
    summary: str
    cloned_from: ProposalClonedFromOut | None = None
    changes_from_previous: list[str] = Field(default_factory=list)
    allowed_variants: list[ProposalVariant] = Field(default_factory=list)
    preferred_variant: ProposalVariant
    publish_blockers: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    expires_at: datetime
    created_at: datetime
    updated_at: datetime
    actions: list[dict[str, Any]] = Field(default_factory=list)
    hydrated_entities: HydratedEntities = Field(default_factory=HydratedEntities)
    decision: ProposalDecisionSummaryOut | None = None
    execution_result: ProposalExecutionResultOut | None = None
    error: ProposalErrorOut | None = None


class BeginDecisionOut(BaseModel):
    """Canonical payload returned by `POST /v1/proposals/{proposal_id}/begin-decision`."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    owner_user_id: str
    conversation_id: str
    org_id: int
    revision: int
    status: ProposalStatus
    decision: Literal["approve", "cancel"]
    variant: ProposalVariant | None = None
    content_hash: str | None = None
    actions: list[dict[str, Any]] = Field(default_factory=list)
    expected_versions: dict[str, str] = Field(default_factory=dict)
