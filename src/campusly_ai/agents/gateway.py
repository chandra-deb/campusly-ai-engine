"""Model gateway protocol and error type."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from campusly_ai.agents.context import LeaderStatementContext, QuestionContext
from campusly_ai.agents.decisions import AnswerDecision, KnowledgeDecision
from campusly_ai.core.models import PublicActivity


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
        lookup: Callable[[str], Awaitable[list[PublicActivity]]],
    ) -> AnswerDecision:
        """Produce a grounded, typed AnswerDecision for a student question."""
        ...

    async def extract_knowledge(
        self,
        ctx: LeaderStatementContext,
    ) -> KnowledgeDecision:
        """Extract knowledge updates, resolved escalations, and conflicts from a leader message."""
        ...
