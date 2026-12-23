"""Model gateway protocol and error type."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from campusly_ai.agents.context import (
    ActivityLookupResult,
    ActivityRecheckContext,
    DraftReplyContext,
    LeaderStatementContext,
    QuestionContext,
)
from campusly_ai.agents.decisions import (
    ActivityRecheckDecision,
    AnswerDecision,
    DraftReplyDecision,
    KnowledgeDecision,
)
from campusly_ai.agents.personal_models import (
    PersonalAssistantDecision,
    PersonalAssistantTools,
    PersonalDmContext,
)

ActivityLookupFn = Callable[[str], Awaitable[list[ActivityLookupResult]]]


class ModelError(Exception):
    """Raised when the configured LLM provider fails or times out."""


class ModelGateway(Protocol):
    """Abstract interface over the configured LLM (implemented by PydanticAIGateway)."""

    async def is_activity_question(
        self,
        text: str,
        *,
        titles: Sequence[str],
        topics: Sequence[str],
    ) -> bool:
        """Return True if an ambiguous message is an activity/group question."""
        ...

    async def answer(
        self,
        ctx: QuestionContext,
        *,
        lookup: ActivityLookupFn,
    ) -> AnswerDecision:
        """Produce a grounded, typed AnswerDecision for a student question."""
        ...

    async def extract_knowledge(
        self,
        ctx: LeaderStatementContext,
    ) -> KnowledgeDecision:
        """Extract knowledge updates, resolved escalations, and conflicts from a leader message."""
        ...

    async def draft_reply(
        self,
        ctx: DraftReplyContext,
        *,
        lookup: ActivityLookupFn,
    ) -> DraftReplyDecision:
        """Draft a grounded reply for a leader answering a private student DM."""
        ...

    async def recheck_activity_conflicts(
        self,
        ctx: ActivityRecheckContext,
    ) -> ActivityRecheckDecision:
        """Compare updated live Core activity details against local knowledge & Core conflicts."""
        ...

    async def personal_assistant(
        self,
        ctx: PersonalDmContext,
        *,
        tools: PersonalAssistantTools,
    ) -> PersonalAssistantDecision:
        """Handle one Personal Assistant DM turn using strictly read-only/validate Core tools."""
        ...
