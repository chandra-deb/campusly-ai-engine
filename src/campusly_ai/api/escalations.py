"""Core -> AI Leader Panel escalation listing, dismiss, and 1-tap conflict resolution endpoints."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Annotated, Any, Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.groups import require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.knowledge.store import (
    ConflictAlreadyClosedError,
    ConflictNotFoundError,
    ConflictResolutionError,
    EscalationAlreadyClosedError,
    EscalationNotFoundError,
    EscalationNotQuestionError,
    answer_escalation,
    dismiss_escalation,
    is_core_conflict,
    list_escalations,
    resolve_conflict,
)

router = APIRouter(prefix="/v1/groups/{group_id}", tags=["Escalations"])

_IDEM_KEY_PATTERN = r"^[A-Za-z0-9._-]{1,128}$"
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}

EscalationStatus = Literal["open", "closed"]
EscalationStatusFilter = Literal["open", "closed", "all"]
KnowledgeStatus = Literal["answer", "pending"]
KnowledgeSourceKind = Literal["chat", "manual"]


class QuestionEscalationOut(BaseModel):
    """Unanswered question escalation card."""

    id: int
    group_id: str
    kind: Literal["question"] = "question"
    status: EscalationStatus
    message_id: UUID
    message_seq: int
    asker_sub: str | None
    activity_id: int | None
    topic: str
    closed_reason: str | None
    closed_by: str | None
    created_at: datetime
    closed_at: datetime | None


class ConflictItemSummaryOut(BaseModel):
    """Referenced knowledge item inside a conflict card (redacts cross-group message IDs)."""

    id: int
    group_id: str
    is_local: bool
    activity_id: int | None
    topic: str
    statement: str
    status: KnowledgeStatus
    is_active: bool
    source_kind: KnowledgeSourceKind
    source_message_id: UUID | None
    source_seq: int | None
    author_sub: str
    stated_at: datetime


class ConflictEscalationOut(BaseModel):
    """Actionable 1-tap conflict escalation card."""

    id: int
    group_id: str
    kind: Literal["conflict"] = "conflict"
    conflict_type: Literal["leader_vs_leader", "leader_vs_core"]
    status: EscalationStatus
    message_id: UUID
    message_seq: int
    activity_id: int | None
    topic: str
    knowledge_item_ids: list[int]
    items: list[ConflictItemSummaryOut]
    conflict_details: dict[str, Any] | None
    resolution: dict[str, Any] | None
    closed_reason: str | None
    closed_by: str | None
    created_at: datetime
    closed_at: datetime | None


class EscalationListOut(BaseModel):
    """Questions and conflicts cleanly separated for the Leader Panel."""

    questions: list[QuestionEscalationOut]
    conflicts: list[ConflictEscalationOut]


class DismissEscalationOut(BaseModel):
    """Response body for POST /v1/groups/{group_id}/escalations/{escalation_id}/dismiss."""

    id: int
    group_id: str
    kind: Literal["question", "conflict"]
    status: Literal["closed"]
    closed_reason: Literal["dismissed"]
    closed_at: datetime
    closed_by: str | None


class AnswerEscalationInput(BaseModel):
    """Strict body for POST /v1/groups/{group_id}/escalations/{escalation_id}/answer."""

    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(pattern=_IDEM_KEY_PATTERN)
    reply_text: str = Field(min_length=1, max_length=2000)
    post_reply_to_group: bool = True
    save_to_knowledge: bool = True
    topic: str | None = Field(default=None, max_length=120)
    statement: str | None = Field(default=None, max_length=1000)
    activity_id: int | None = Field(default=None, ge=1)
    author_sub: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _validate_fields(self) -> AnswerEscalationInput:
        self.reply_text = self.reply_text.strip()
        if not self.reply_text:
            raise ValueError("'reply_text' must not be blank")
        if self.topic is not None:
            self.topic = self.topic.strip()
            if not self.topic:
                raise ValueError("'topic' must not be blank")
        if self.statement is not None:
            self.statement = self.statement.strip()
            if not self.statement:
                raise ValueError("'statement' must not be blank")
        if self.author_sub is not None:
            self.author_sub = self.author_sub.strip()
            if not self.author_sub:
                raise ValueError("'author_sub' must not be blank")
        if not self.save_to_knowledge and (
            self.topic is not None or self.statement is not None or self.activity_id is not None
        ):
            raise ValueError(
                "'topic', 'statement', and 'activity_id' must be omitted or null when "
                "save_to_knowledge is false"
            )
        return self


class AnswerEscalationOut(BaseModel):
    """Response body for POST /v1/groups/{group_id}/escalations/{escalation_id}/answer."""

    escalation_id: int
    group_id: str
    message_seq: int
    status: Literal["closed"]
    closed_reason: Literal["answered"]
    closed_at: datetime
    closed_by: str | None
    knowledge_item_id: int | None


SingleEscalationOut = Annotated[
    QuestionEscalationOut | ConflictEscalationOut,
    Field(discriminator="kind"),
]


class ChooseItemResolutionInput(BaseModel):
    """Pick a winning knowledge item to resolve a leader-vs-leader conflict."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["choose_item"]
    winning_item_id: int = Field(ge=1)
    idempotency_key: str | None = Field(default=None, pattern=_IDEM_KEY_PATTERN)


class ConfirmCoreResolutionInput(BaseModel):
    """Confirm the Core activity page is authoritative for a leader-vs-Core conflict."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm_core"]
    idempotency_key: str | None = Field(default=None, pattern=_IDEM_KEY_PATTERN)


ResolveConflictInput = Annotated[
    ChooseItemResolutionInput | ConfirmCoreResolutionInput,
    Field(discriminator="action"),
]


class ResolveConflictOut(BaseModel):
    """DB-only 1-tap conflict resolution outcome plus editable clarification suggestion."""

    conflict_id: int
    group_id: str
    status: Literal["closed"]
    closed_reason: Literal["resolved"]
    closed_at: datetime
    closed_by: str | None
    resolution: dict[str, Any]
    clarification_suggestion: str
    closed_related_conflict_ids: list[int]


def _to_question_out(esc: Escalation) -> QuestionEscalationOut:
    return QuestionEscalationOut(
        id=esc.id,
        group_id=esc.group_id,
        status=cast(EscalationStatus, esc.status),
        message_id=esc.message_id,
        message_seq=esc.message_seq,
        asker_sub=esc.asker_sub,
        activity_id=esc.activity_id,
        topic=esc.topic,
        closed_reason=esc.closed_reason,
        closed_by=esc.closed_by,
        created_at=esc.created_at,
        closed_at=esc.closed_at,
    )


def _to_conflict_item_out(item: KnowledgeItem, *, viewer_group_id: str) -> ConflictItemSummaryOut:
    is_local = item.group_id == viewer_group_id
    return ConflictItemSummaryOut(
        id=item.id,
        group_id=item.group_id,
        is_local=is_local,
        activity_id=item.activity_id,
        topic=item.topic,
        statement=item.statement,
        status=cast(KnowledgeStatus, item.status),
        is_active=item.superseded_by is None and item.removed_at is None,
        source_kind=cast(KnowledgeSourceKind, item.source_kind),
        # Never leak another group's in-room messageId or sequence number across groups.
        source_message_id=item.source_message_id if is_local else None,
        source_seq=item.source_seq if is_local else None,
        author_sub=item.author_sub,
        stated_at=item.stated_at,
    )


def _to_conflict_out(
    esc: Escalation,
    items_by_id: dict[int, KnowledgeItem],
    *,
    viewer_group_id: str,
) -> ConflictEscalationOut:
    hydrated = [
        _to_conflict_item_out(items_by_id[iid], viewer_group_id=viewer_group_id)
        for iid in esc.knowledge_item_ids
        if iid in items_by_id
    ]
    return ConflictEscalationOut(
        id=esc.id,
        group_id=esc.group_id,
        conflict_type="leader_vs_core" if is_core_conflict(esc) else "leader_vs_leader",
        status=cast(EscalationStatus, esc.status),
        message_id=esc.message_id,
        message_seq=esc.message_seq,
        activity_id=esc.activity_id,
        topic=esc.topic,
        knowledge_item_ids=list(esc.knowledge_item_ids),
        items=hydrated,
        conflict_details=esc.conflict_details,
        resolution=esc.resolution,
        closed_reason=esc.closed_reason,
        closed_by=esc.closed_by,
        created_at=esc.created_at,
        closed_at=esc.closed_at,
    )


@router.get("/escalations", response_model=EscalationListOut)
async def get_group_escalations(
    group_id: str,
    request: Request,
    status_filter: EscalationStatusFilter = Query(default="open", alias="status"),
    limit: int = Query(default=100, ge=1, le=200),
    _claims: CoreClaims = Depends(require_scope("escalations:read")),
) -> EscalationListOut | JSONResponse:
    """List open (or closed/all) questions and conflicts separated cleanly for one group."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == group_id))
        ).scalar_one_or_none()
        if group is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND, content={"error": "group_not_found"}
            )

        questions = await list_escalations(
            session, group.id, status=status_filter, kind="question", limit=limit
        )
        conflicts = await list_escalations(
            session, group.id, status=status_filter, kind="conflict", limit=limit
        )

        referenced_ids = list(
            dict.fromkeys(iid for conf in conflicts for iid in conf.knowledge_item_ids)
        )
        items_by_id: dict[int, KnowledgeItem] = {}
        if referenced_ids:
            # Defense in depth: only hydrate referenced items belonging to the same org.
            rows = (
                await session.execute(
                    select(KnowledgeItem).where(
                        KnowledgeItem.id.in_(referenced_ids),
                        KnowledgeItem.org_id == group.org_id,
                    )
                )
            ).scalars()
            items_by_id = {item.id: item for item in rows.all()}

    return EscalationListOut(
        questions=[_to_question_out(q) for q in questions],
        conflicts=[_to_conflict_out(c, items_by_id, viewer_group_id=group.id) for c in conflicts],
    )


@router.get("/escalations/{escalation_id}", response_model=SingleEscalationOut)
async def get_group_escalation(
    group_id: str,
    escalation_id: int,
    request: Request,
    response: Response,
    _claims: CoreClaims = Depends(require_scope("escalations:read")),
) -> QuestionEscalationOut | ConflictEscalationOut | JSONResponse:
    """Fetch one local question or conflict escalation (with sibling redaction on conflicts)."""
    response.headers["Cache-Control"] = "no-store"
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == group_id))
        ).scalar_one_or_none()
        if group is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"error": "group_not_found"},
                headers=_NO_STORE_HEADERS,
            )

        esc = (
            await session.execute(
                select(Escalation).where(
                    Escalation.id == escalation_id,
                    Escalation.group_id == group.id,
                )
            )
        ).scalar_one_or_none()
        if esc is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content={"error": "escalation_not_found"},
                headers=_NO_STORE_HEADERS,
            )

        if esc.kind == "question":
            return _to_question_out(esc)

        items_by_id: dict[int, KnowledgeItem] = {}
        if esc.knowledge_item_ids:
            rows = (
                await session.execute(
                    select(KnowledgeItem).where(
                        KnowledgeItem.id.in_(list(esc.knowledge_item_ids)),
                        KnowledgeItem.org_id == group.org_id,
                    )
                )
            ).scalars()
            items_by_id = {item.id: item for item in rows.all()}
        return _to_conflict_out(esc, items_by_id, viewer_group_id=group.id)


@router.post(
    "/escalations/{escalation_id}/answer",
    response_model=AnswerEscalationOut,
)
async def answer_group_escalation(
    group_id: str,
    escalation_id: int,
    body: AnswerEscalationInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("escalations:write")),
) -> AnswerEscalationOut | JSONResponse:
    """Close-first idempotent answer for an open question escalation."""
    response.headers["Cache-Control"] = "no-store"
    actor_id = claims.actor_id.strip() if claims.actor_id else None
    resolved_author = body.author_sub or actor_id
    if body.save_to_knowledge and not resolved_author:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": "author_required"},
            headers=_NO_STORE_HEADERS,
        )

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock

    async with session_factory() as session:
        async with session.begin():
            group = (
                await session.execute(
                    select(Group).where(Group.id == group_id).with_for_update(key_share=True)
                )
            ).scalar_one_or_none()
            if group is None:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "group_not_found"},
                    headers=_NO_STORE_HEADERS,
                )
            try:
                result = await answer_escalation(
                    session,
                    group.id,
                    escalation_id,
                    org_id=group.org_id,
                    idempotency_key=body.idempotency_key,
                    reply_text=body.reply_text,
                    post_reply_to_group=body.post_reply_to_group,
                    save_to_knowledge=body.save_to_knowledge,
                    topic=body.topic,
                    statement=body.statement,
                    activity_id=body.activity_id,
                    author_sub=resolved_author,
                    now=clock(),
                    actor_id=actor_id,
                )
            except EscalationNotFoundError:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "escalation_not_found"},
                    headers=_NO_STORE_HEADERS,
                )
            except EscalationNotQuestionError:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "escalation_not_question"},
                    headers=_NO_STORE_HEADERS,
                )
            except EscalationAlreadyClosedError:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "escalation_already_closed"},
                    headers=_NO_STORE_HEADERS,
                )

            esc = result.escalation
            closed_at = esc.closed_at if esc.closed_at is not None else clock()
            return AnswerEscalationOut(
                escalation_id=esc.id,
                group_id=esc.group_id,
                message_seq=esc.message_seq,
                status="closed",
                closed_reason="answered",
                closed_at=closed_at,
                closed_by=esc.closed_by,
                knowledge_item_id=result.knowledge_item_id,
            )


@router.post(
    "/escalations/{escalation_id}/dismiss",
    response_model=DismissEscalationOut,
)
async def dismiss_group_escalation(
    group_id: str,
    escalation_id: int,
    request: Request,
    claims: CoreClaims = Depends(require_scope("escalations:write")),
) -> DismissEscalationOut | JSONResponse:
    """Dismiss an open question or conflict escalation owned by `group_id`."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    actor_id = claims.actor_id.strip() if claims.actor_id else None

    async with session_factory() as session:
        async with session.begin():
            group = (
                await session.execute(
                    select(Group).where(Group.id == group_id).with_for_update(key_share=True)
                )
            ).scalar_one_or_none()
            if group is None:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND, content={"error": "group_not_found"}
                )
            try:
                esc = await dismiss_escalation(
                    session,
                    group.id,
                    escalation_id,
                    now=clock(),
                    actor_id=actor_id,
                )
            except EscalationNotFoundError:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "escalation_not_found"},
                )
            except EscalationAlreadyClosedError:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "escalation_already_closed"},
                )
            closed_at = esc.closed_at if esc.closed_at is not None else clock()
            return DismissEscalationOut(
                id=esc.id,
                group_id=esc.group_id,
                kind=cast(Literal["question", "conflict"], esc.kind),
                status="closed",
                closed_reason="dismissed",
                closed_at=closed_at,
                closed_by=esc.closed_by,
            )


@router.post(
    "/conflicts/{conflict_id}/resolve",
    response_model=ResolveConflictOut,
)
async def resolve_group_conflict(
    group_id: str,
    conflict_id: int,
    body: ResolveConflictInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("escalations:write")),
) -> ResolveConflictOut | JSONResponse:
    """Resolve an open local conflict DB-only and return an editable clarification suggestion."""
    response.headers["Cache-Control"] = "no-store"
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    actor_id = claims.actor_id.strip() if claims.actor_id else None

    winning_item_id = body.winning_item_id if isinstance(body, ChooseItemResolutionInput) else None

    async with session_factory() as session:
        async with session.begin():
            group = (
                await session.execute(
                    select(Group).where(Group.id == group_id).with_for_update(key_share=True)
                )
            ).scalar_one_or_none()
            if group is None:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "group_not_found"},
                    headers=_NO_STORE_HEADERS,
                )
            try:
                result = await resolve_conflict(
                    session,
                    group.id,
                    conflict_id,
                    org_id=group.org_id,
                    action=body.action,
                    winning_item_id=winning_item_id,
                    idempotency_key=body.idempotency_key,
                    now=clock(),
                    actor_id=actor_id,
                )
            except ConflictNotFoundError:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "conflict_not_found"},
                    headers=_NO_STORE_HEADERS,
                )
            except ConflictAlreadyClosedError:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "conflict_already_closed"},
                    headers=_NO_STORE_HEADERS,
                )
            except ConflictResolutionError as exc:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": exc.code},
                    headers=_NO_STORE_HEADERS,
                )
            esc = result.conflict
            closed_at = esc.closed_at if esc.closed_at is not None else clock()
            resolution = esc.resolution if esc.resolution is not None else {}
            return ResolveConflictOut(
                conflict_id=esc.id,
                group_id=esc.group_id,
                status="closed",
                closed_reason="resolved",
                closed_at=closed_at,
                closed_by=esc.closed_by,
                resolution=resolution,
                clarification_suggestion=result.clarification_suggestion,
                closed_related_conflict_ids=result.closed_related_conflict_ids,
            )
