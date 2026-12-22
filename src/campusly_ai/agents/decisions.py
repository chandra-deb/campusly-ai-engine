"""Typed model decision schemas aligned with cams-h5 assistant outcomes."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Outcome(StrEnum):
    """Assistant reply outcomes matching `cams-h5` AssistantOutcome (plus internal `silent`)."""

    ANSWER = "answer"
    UNDECIDED = "undecided"
    PASSED_ON = "passed-on"
    ALREADY_ESCALATED = "already-escalated"
    CONFIRMING = "confirming"
    PUBLIC_ONLY = "public-only"
    CHOOSE_ACTIVITY = "choose-activity"
    PERSONAL_STATUS = "personal-status"
    DECLINE = "decline"
    SILENT = "silent"


class SourceRef(BaseModel):
    """Citation reference pointing to either a Core activity or a knowledge item."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["activity", "knowledge"]
    ref: int


class SuggestionItem(BaseModel):
    """Quick-reply chip shown on `choose-activity` (or follow-up) cards in cams-h5."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=60)
    message: str = Field(min_length=1, max_length=200)


class AnswerDecision(BaseModel):
    """Structured model output for a student question run."""

    model_config = ConfigDict(extra="forbid")

    outcome: Outcome
    topic: str = Field(default="general", max_length=80)
    activity_id: int | None = None
    reply_text: str | None = None
    sources: list[SourceRef] = Field(default_factory=list)
    suggestions: list[SuggestionItem] = Field(default_factory=list)
    escalation_id: int | None = None


class KnowledgeChange(BaseModel):
    """One proposed knowledge mutation extracted from a leader statement."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["add", "supersede", "resolve_pending"]
    topic: str = Field(min_length=1, max_length=80)
    statement: str = Field(min_length=1, max_length=600)
    status: Literal["answer", "pending"]
    activity_id: int | None = None
    target_item_id: int | None = None


class ConflictFinding(BaseModel):
    """Detected contradiction between leader statements or between a leader and Core."""

    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=80)
    item_ids: list[int] = Field(default_factory=list)
    core_activity_id: int | None = None
    core_field: str | None = None
    core_value: str | None = None
    leader_quote: str | None = None
    description: str = Field(min_length=1, max_length=400)


class KnowledgeDecision(BaseModel):
    """Structured model output for a leader-statement run."""

    model_config = ConfigDict(extra="forbid")

    changes: list[KnowledgeChange] = Field(default_factory=list)
    answers_escalation_ids: list[int] = Field(default_factory=list)
    conflicts: list[ConflictFinding] = Field(default_factory=list)


class DraftOutcome(StrEnum):
    """Grounded outcomes for private 1-to-1 DM Draft Reply."""

    ANSWER = "answer"
    UNDECIDED = "undecided"
    CONFIRMING = "confirming"
    PUBLIC_ONLY = "public-only"
    AMBIGUOUS = "ambiguous"
    UNANSWERED = "unanswered"
    DECLINE = "decline"


class DraftReplyDecision(BaseModel):
    """Structured model output for a leader DM draft reply."""

    model_config = ConfigDict(extra="forbid")

    outcome: DraftOutcome
    topic: str = Field(default="general", max_length=80)
    activity_id: int | None = None
    draft_text: str | None = Field(default=None, max_length=1200)
    note: str | None = Field(default=None, max_length=300)
    sources: list[SourceRef] = Field(default_factory=list, max_length=12)


class ActivityRecheckConflict(BaseModel):
    """Detected contradiction between local active knowledge and an updated Core activity."""

    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=80)
    item_ids: list[int] = Field(min_length=1)
    core_field: str = Field(min_length=1, max_length=80)
    core_value: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=1, max_length=400)


class ActivityRecheckDecision(BaseModel):
    """Structured model output when re-checking local conflicts after a Core activity edit."""

    model_config = ConfigDict(extra="forbid")

    resolved_conflict_ids: list[int] = Field(default_factory=list)
    new_conflicts: list[ActivityRecheckConflict] = Field(default_factory=list)
