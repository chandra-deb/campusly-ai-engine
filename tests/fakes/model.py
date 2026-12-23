"""Deterministic scripted ModelGateway fake for automated tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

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
from campusly_ai.agents.gateway import ActivityLookupFn, ModelError
from campusly_ai.agents.personal_models import (
    PersonalAssistantDecision,
    PersonalAssistantTools,
    PersonalDmContext,
)

PersonalHandlerFn = Callable[
    [PersonalDmContext, PersonalAssistantTools],
    Awaitable[PersonalAssistantDecision],
]


class FakeGateway:
    """Pops scripted responses in order and records every received context."""

    def __init__(
        self,
        *,
        answers: Sequence[AnswerDecision | Exception] = (),
        knowledge: Sequence[KnowledgeDecision | Exception] = (),
        detect: Sequence[bool | Exception] = (),
        drafts: Sequence[DraftReplyDecision | Exception] = (),
        rechecks: Sequence[ActivityRecheckDecision | Exception] = (),
        personal: Sequence[PersonalAssistantDecision | PersonalHandlerFn | Exception] = (),
        lookup_queries: Sequence[str | None] = (),
    ) -> None:
        self._answers: list[AnswerDecision | Exception] = list(answers)
        self._knowledge: list[KnowledgeDecision | Exception] = list(knowledge)
        self._detect: list[bool | Exception] = list(detect)
        self._drafts: list[DraftReplyDecision | Exception] = list(drafts)
        self._rechecks: list[ActivityRecheckDecision | Exception] = list(rechecks)
        self._personal: list[PersonalAssistantDecision | PersonalHandlerFn | Exception] = list(
            personal
        )
        self._lookup_queries: list[str | None] = list(lookup_queries)
        self.received_detects: list[tuple[str, list[str], list[str]]] = []
        self.received_questions: list[QuestionContext] = []
        self.received_leader_statements: list[LeaderStatementContext] = []
        self.received_drafts: list[DraftReplyContext] = []
        self.received_rechecks: list[ActivityRecheckContext] = []
        self.received_personal: list[PersonalDmContext] = []
        self.lookup_results: list[tuple[str, list[ActivityLookupResult]]] = []

    async def is_activity_question(
        self,
        text: str,
        *,
        titles: Sequence[str],
        topics: Sequence[str],
    ) -> bool:
        self.received_detects.append((text, list(titles), list(topics)))
        if not self._detect:
            return True
        item = self._detect.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def answer(
        self,
        ctx: QuestionContext,
        *,
        lookup: ActivityLookupFn,
    ) -> AnswerDecision:
        self.received_questions.append(ctx)
        if self._lookup_queries:
            q = self._lookup_queries.pop(0)
            if q is not None:
                found = await lookup(q)
                self.lookup_results.append((q, found))
        if not self._answers:
            raise ModelError("no scripted answer left")
        item = self._answers.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def extract_knowledge(
        self,
        ctx: LeaderStatementContext,
    ) -> KnowledgeDecision:
        self.received_leader_statements.append(ctx)
        if not self._knowledge:
            return KnowledgeDecision()
        item = self._knowledge.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def draft_reply(
        self,
        ctx: DraftReplyContext,
        *,
        lookup: ActivityLookupFn,
    ) -> DraftReplyDecision:
        self.received_drafts.append(ctx)
        if self._lookup_queries:
            q = self._lookup_queries.pop(0)
            if q is not None:
                found = await lookup(q)
                self.lookup_results.append((q, found))
        if not self._drafts:
            raise ModelError("no scripted draft left")
        item = self._drafts.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def recheck_activity_conflicts(
        self,
        ctx: ActivityRecheckContext,
    ) -> ActivityRecheckDecision:
        self.received_rechecks.append(ctx)
        if not self._rechecks:
            raise ModelError("no scripted recheck left")
        item = self._rechecks.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def personal_assistant(
        self,
        ctx: PersonalDmContext,
        *,
        tools: PersonalAssistantTools,
    ) -> PersonalAssistantDecision:
        self.received_personal.append(ctx)
        if not self._personal:
            raise ModelError("no scripted personal assistant decision left")
        item = self._personal.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return await item(ctx, tools)
        return item
