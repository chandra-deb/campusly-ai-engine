"""Trusted context dataclasses passed into model runs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from campusly_ai.core.models import PublicActivity
from campusly_ai.messaging.models import ChatMessage


@dataclass(frozen=True)
class KnowledgeView:
    """Active knowledge item hydrated with author display name and origin group."""

    id: int
    group_id: str
    group_name: str | None
    activity_id: int | None
    topic: str
    statement: str
    status: str  # 'answer' | 'pending'
    source_message_id: UUID | None
    author_name: str
    stated_at: datetime


@dataclass(frozen=True)
class EscalationView:
    """Open question or conflict escalation visible inside a run."""

    id: int
    kind: str  # 'question' | 'conflict'
    topic: str
    message_id: UUID
    message_seq: int
    activity_id: int | None
    knowledge_item_ids: list[int]
    conflict_details: dict[str, Any] | None = None


@dataclass(frozen=True)
class ActivityLookupResult:
    """One published activity returned by `lookup_activity` plus same-org context."""

    activity: PublicActivity
    same_org_knowledge: list[KnowledgeView] = field(default_factory=list)
    open_conflicts: list[EscalationView] = field(default_factory=list)


@dataclass(frozen=True)
class QuestionContext:
    """Trusted context assembled for a question run."""

    org_id: str
    group_id: str
    asker_sub: str
    asker_name: str
    question: list[ChatMessage]
    recent: list[ChatMessage]
    covered: list[PublicActivity]
    unpublished_ids: list[int]
    knowledge: list[KnowledgeView]
    org_knowledge: list[KnowledgeView]
    open_questions: list[EscalationView]
    open_conflicts: list[EscalationView]


@dataclass(frozen=True)
class LeaderStatementContext:
    """Trusted context assembled for a leader-statement run."""

    org_id: str
    group_id: str
    message: ChatMessage
    author_name: str
    covered: list[PublicActivity]
    knowledge: list[KnowledgeView]
    open_questions: list[EscalationView]
    open_conflicts: list[EscalationView]
    recent: list[ChatMessage]
    org_knowledge: list[KnowledgeView] = field(default_factory=list)


@dataclass(frozen=True)
class DraftTurn:
    """One bounded untrusted turn from a leader's private DM context."""

    sender_role: Literal["student", "leader"]
    text: str


@dataclass(frozen=True)
class LedGroupSummary:
    """Authoritative metadata for one assistant-enabled group managed by the drafting leader."""

    group_id: str
    org_id: str
    name: str
    activity_ids: list[int]


@dataclass(frozen=True)
class DraftReplyContext:
    """Trusted context assembled for synchronous DM Draft Reply (never persisted)."""

    leader_sub: str
    allowed_org_ids: frozenset[str]
    led_groups: list[LedGroupSummary]
    message_text: str
    recent_messages: list[DraftTurn]
    covered: list[PublicActivity]
    hint_activity: PublicActivity | None
    led_knowledge: list[KnowledgeView]
    org_knowledge: list[KnowledgeView]
    open_conflicts: list[EscalationView]


@dataclass(frozen=True)
class ActivityRecheckContext:
    """Trusted context for re-checking local conflicts after a Core activity update."""

    org_id: str
    group_id: str
    activity: PublicActivity
    activity_version: str | None
    reason: str
    covers_activity: bool
    knowledge: list[KnowledgeView]
    open_core_conflicts: list[EscalationView]
