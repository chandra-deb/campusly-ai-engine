"""Core -> AI Leader Panel knowledge CRUD and inline Undo endpoints."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.groups import require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.db.models import Group, KnowledgeItem
from campusly_ai.knowledge.store import (
    KnowledgeClientKeyConflictError,
    KnowledgeInactiveError,
    KnowledgeNotFoundError,
    active_items,
    add_manual_item_idempotent,
    supersede_manual,
    undo_item,
)

router = APIRouter(prefix="/v1/groups/{group_id}/knowledge", tags=["Knowledge"])

_CLIENT_KEY_PATTERN = r"^[A-Za-z0-9._-]{1,128}$"
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}

KnowledgeStatus = Literal["answer", "pending"]
KnowledgeSourceKind = Literal["chat", "manual"]


class KnowledgeItemOut(BaseModel):
    """Serialized active knowledge item owned by one group."""

    id: int
    org_id: str
    group_id: str
    activity_id: int | None
    topic: str
    statement: str
    status: KnowledgeStatus
    source_kind: KnowledgeSourceKind
    source_message_id: UUID | None
    source_seq: int | None
    author_sub: str
    stated_at: datetime
    created_at: datetime


class KnowledgeListOut(BaseModel):
    """Paginated list of active local knowledge items."""

    items: list[KnowledgeItemOut]
    next_cursor: int | None


class CreateKnowledgeInput(BaseModel):
    """Strict body for POST /v1/groups/{group_id}/knowledge."""

    model_config = ConfigDict(extra="forbid")

    topic: str = Field(min_length=1, max_length=120)
    statement: str = Field(min_length=1, max_length=1000)
    status: KnowledgeStatus = "answer"
    activity_id: int | None = Field(default=None, ge=1)
    author_sub: str | None = Field(default=None, max_length=128)
    client_key: str | None = Field(default=None, pattern=_CLIENT_KEY_PATTERN)

    @model_validator(mode="after")
    def _normalize(self) -> CreateKnowledgeInput:
        self.topic = self.topic.strip()
        self.statement = self.statement.strip()
        if not self.topic:
            raise ValueError("'topic' must not be blank")
        if not self.statement:
            raise ValueError("'statement' must not be blank")
        if self.author_sub is not None:
            self.author_sub = self.author_sub.strip()
            if not self.author_sub:
                raise ValueError("'author_sub' must not be blank")
        return self


class UpdateKnowledgeInput(BaseModel):
    """Strict body for PATCH /v1/groups/{group_id}/knowledge/{item_id}."""

    model_config = ConfigDict(extra="forbid")

    topic: str | None = Field(default=None, max_length=120)
    statement: str | None = Field(default=None, max_length=1000)
    status: KnowledgeStatus | None = None
    activity_id: int | None = Field(default=None, ge=1)
    author_sub: str | None = Field(default=None, max_length=128)
    client_key: str | None = Field(default=None, pattern=_CLIENT_KEY_PATTERN)

    @model_validator(mode="after")
    def _validate_patch(self) -> UpdateKnowledgeInput:
        mutable_fields = {"topic", "statement", "status", "activity_id"}
        if not (self.model_fields_set & mutable_fields):
            raise ValueError("at least one of topic, statement, status, or activity_id is required")
        if "topic" in self.model_fields_set:
            if self.topic is None or not self.topic.strip():
                raise ValueError("'topic' must be a non-empty string")
            self.topic = self.topic.strip()
        if "statement" in self.model_fields_set:
            if self.statement is None or not self.statement.strip():
                raise ValueError("'statement' must be a non-empty string")
            self.statement = self.statement.strip()
        if "status" in self.model_fields_set and self.status is None:
            raise ValueError("'status' cannot be null")
        if "author_sub" in self.model_fields_set:
            if self.author_sub is None or not self.author_sub.strip():
                raise ValueError("'author_sub' must be a non-empty string")
            self.author_sub = self.author_sub.strip()
        return self


class UpdateKnowledgeOut(BaseModel):
    """Response body for PATCH /v1/groups/{group_id}/knowledge/{item_id}."""

    item: KnowledgeItemOut
    superseded_item_id: int
    closed_conflict_ids: list[int]


def _to_item_out(item: KnowledgeItem) -> KnowledgeItemOut:
    return KnowledgeItemOut(
        id=item.id,
        org_id=item.org_id,
        group_id=item.group_id,
        activity_id=item.activity_id,
        topic=item.topic,
        statement=item.statement,
        status=cast(KnowledgeStatus, item.status),
        source_kind=cast(KnowledgeSourceKind, item.source_kind),
        source_message_id=item.source_message_id,
        source_seq=item.source_seq,
        author_sub=item.author_sub,
        stated_at=item.stated_at,
        created_at=item.created_at,
    )


@router.get("", response_model=KnowledgeListOut)
async def list_knowledge(
    group_id: str,
    request: Request,
    source_message_id: UUID | None = Query(default=None),
    activity_id: int | None = Query(default=None, ge=1),
    status_filter: KnowledgeStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=200),
    cursor: int | None = Query(default=None, ge=1),
    _claims: CoreClaims = Depends(require_scope("knowledge:read")),
) -> KnowledgeListOut | JSONResponse:
    """List active local knowledge items for one group (supports inline Undo lookup)."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        group = (
            await session.execute(select(Group.id).where(Group.id == group_id))
        ).scalar_one_or_none()
        if group is None:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND, content={"error": "group_not_found"}
            )
        rows = await active_items(
            session,
            group_id,
            source_message_id=source_message_id,
            activity_id=activity_id,
            status=status_filter,
            cursor=cursor,
            limit=limit + 1,
        )

    next_cursor: int | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_cursor = rows[-1].id
    return KnowledgeListOut(
        items=[_to_item_out(row) for row in rows],
        next_cursor=next_cursor,
    )


@router.post("", response_model=KnowledgeItemOut, status_code=status.HTTP_201_CREATED)
async def create_knowledge(
    group_id: str,
    body: CreateKnowledgeInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("knowledge:write")),
) -> KnowledgeItemOut | JSONResponse:
    """Manually add a local knowledge item (idempotent `200 OK` on `client_key` replay)."""
    response.headers["Cache-Control"] = "no-store"
    resolved_author = body.author_sub or (claims.actor_id.strip() if claims.actor_id else None)
    if not resolved_author:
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
            item, created = await add_manual_item_idempotent(
                session,
                group.id,
                org_id=group.org_id,
                activity_id=body.activity_id,
                topic=body.topic,
                statement=body.statement,
                status=body.status,
                author_sub=resolved_author,
                stated_at=clock(),
                client_key=body.client_key,
            )
            if not created:
                response.status_code = status.HTTP_200_OK
            return _to_item_out(item)


@router.patch("/{item_id}", response_model=UpdateKnowledgeOut)
async def update_knowledge(
    group_id: str,
    item_id: int,
    body: UpdateKnowledgeInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("knowledge:write")),
) -> UpdateKnowledgeOut | JSONResponse:
    """Edit an active local knowledge item by superseding it with a manual replacement."""
    response.headers["Cache-Control"] = "no-store"
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    actor_id = claims.actor_id.strip() if claims.actor_id else None
    resolved_author = body.author_sub or actor_id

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
                new_item, closed_conflict_ids = await supersede_manual(
                    session,
                    group.id,
                    item_id,
                    topic=body.topic if "topic" in body.model_fields_set else None,
                    statement=body.statement if "statement" in body.model_fields_set else None,
                    status=body.status if "status" in body.model_fields_set else None,
                    activity_id=body.activity_id,
                    update_activity_id="activity_id" in body.model_fields_set,
                    author_sub=resolved_author,
                    client_key=body.client_key,
                    now=clock(),
                    actor_id=actor_id,
                )
            except KnowledgeNotFoundError:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "knowledge_not_found"},
                    headers=_NO_STORE_HEADERS,
                )
            except KnowledgeClientKeyConflictError:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "client_key_conflict"},
                    headers=_NO_STORE_HEADERS,
                )
            except KnowledgeInactiveError:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "knowledge_inactive"},
                    headers=_NO_STORE_HEADERS,
                )
            return UpdateKnowledgeOut(
                item=_to_item_out(new_item),
                superseded_item_id=item_id,
                closed_conflict_ids=closed_conflict_ids,
            )


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_knowledge(
    group_id: str,
    item_id: int,
    request: Request,
    claims: CoreClaims = Depends(require_scope("knowledge:write")),
) -> Response:
    """Soft-remove a local knowledge item (Leader Panel delete / inline Undo)."""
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
                await undo_item(
                    session,
                    group.id,
                    item_id,
                    now=clock(),
                    actor_id=actor_id,
                )
            except KnowledgeNotFoundError:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "knowledge_not_found"},
                )
            except KnowledgeInactiveError:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "knowledge_inactive"},
                )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
