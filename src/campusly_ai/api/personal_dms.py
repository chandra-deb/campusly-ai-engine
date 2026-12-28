"""Core -> AI V2 Personal Assistant DM lifecycle endpoints (/v1/personal-dms/{user_id})."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.groups import require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.db.models import Group, PersonalDm, Run
from campusly_ai.execution.queue import (
    cancel_pending_personal_dm_runs,
    enqueue_personal_dm_notification,
)
from campusly_ai.messaging.models import MAX_SAFE_INT
from campusly_ai.proposals.store import cancel_open_proposals_for_removed_dm

router = APIRouter(prefix="/v1/personal-dms", tags=["Personal DMs"])

_USER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,124}$")
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


class RegisterPersonalDmInput(BaseModel):
    """Strict body for PUT /v1/personal-dms/{user_id}."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: UUID
    agent_sub: str = Field(pattern=r"^pa-[A-Za-z0-9._-]{1,124}$")
    agent_joined_seq: int = Field(default=0, ge=0)


def _validate_clean_messaging_text(value: object) -> object:
    if isinstance(value, str):
        cleaned = value.strip()
        if "\x00" in cleaned or any(0xD800 <= ord(ch) <= 0xDFFF for ch in cleaned):
            raise ValueError("text must not contain NUL or lone UTF-16 surrogates")
        return cleaned
    return value


class NotificationSuggestionInput(BaseModel):
    """Structured quick-reply chip attached to a Core-pushed Personal DM notification."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=80)
    message: str = Field(min_length=1, max_length=240)

    @field_validator("label", "message", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        return _validate_clean_messaging_text(value)


class PersonalDmNotificationInput(BaseModel):
    """Strict body for POST /v1/personal-dms/{user_id}/notifications."""

    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")
    headline: str = Field(min_length=1, max_length=80)
    body: str = Field(min_length=1, max_length=800)
    severity: Literal["info", "success", "warning", "error"]
    scheduled_action_id: UUID | None = None
    activity_id: int | None = Field(default=None, ge=1, le=MAX_SAFE_INT)
    suggestions: list[NotificationSuggestionInput] = Field(default_factory=list, max_length=4)

    @field_validator("headline", "body", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        return _validate_clean_messaging_text(value)

    @field_validator("activity_id", mode="before")
    @classmethod
    def _reject_bool_activity_id(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("activity_id must be a positive integer, not a boolean")
        return value


class PersonalDmNotificationOut(BaseModel):
    """Response body for POST /v1/personal-dms/{user_id}/notifications."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["queued"] = "queued"
    idempotency_key: str


@router.put("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def register_personal_dm(
    user_id: str,
    body: RegisterPersonalDmInput,
    request: Request,
    _claims: CoreClaims = Depends(require_scope("personal_dms:write")),
) -> Response:
    """Idempotently register an organizer's dedicated Personal Assistant DM.

    Enforces `agent_sub == f'pa-{user_id}'` and global `conversation_id` uniqueness across
    both `groups` and `personal_dms`.
    """
    if not _USER_ID_RE.fullmatch(user_id) or body.agent_sub != f"pa-{user_id}":
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": "invalid_agent_sub"},
            headers=_NO_STORE_HEADERS,
        )

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    now = clock()

    try:
        for _ in range(2):
            async with session_factory() as session:
                async with session.begin():
                    # Serialize global conversation_id claims across `groups` and `personal_dms`.
                    await session.execute(
                        text("SELECT pg_advisory_xact_lock(hashtext(:cid))"),
                        {"cid": str(body.conversation_id)},
                    )

                    conflict_group = (
                        await session.execute(
                            select(Group.id).where(Group.conversation_id == body.conversation_id)
                        )
                    ).scalar_one_or_none()
                    if conflict_group is not None:
                        return JSONResponse(
                            status_code=status.HTTP_409_CONFLICT,
                            content={"error": "personal_dm_conflict"},
                            headers=_NO_STORE_HEADERS,
                        )

                    conflict_dm = (
                        await session.execute(
                            select(PersonalDm.user_id).where(
                                PersonalDm.conversation_id == body.conversation_id,
                                PersonalDm.user_id != user_id,
                            )
                        )
                    ).scalar_one_or_none()
                    if conflict_dm is not None:
                        return JSONResponse(
                            status_code=status.HTTP_409_CONFLICT,
                            content={"error": "personal_dm_conflict"},
                            headers=_NO_STORE_HEADERS,
                        )

                    insert_stmt = (
                        pg_insert(PersonalDm)
                        .values(
                            user_id=user_id,
                            conversation_id=body.conversation_id,
                            agent_sub=body.agent_sub,
                            agent_joined_seq=body.agent_joined_seq,
                            cursor_seq=body.agent_joined_seq,
                            created_at=now,
                            updated_at=now,
                        )
                        .on_conflict_do_nothing(index_elements=[PersonalDm.user_id])
                        .returning(PersonalDm.user_id)
                    )
                    inserted = (await session.execute(insert_stmt)).scalar_one_or_none()
                    if inserted is not None:
                        return Response(
                            status_code=status.HTTP_204_NO_CONTENT,
                            headers=_NO_STORE_HEADERS,
                        )

                    existing = (
                        await session.execute(
                            select(PersonalDm)
                            .where(PersonalDm.user_id == user_id)
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        if (
                            existing.conversation_id != body.conversation_id
                            or existing.agent_sub != body.agent_sub
                        ):
                            return JSONResponse(
                                status_code=status.HTTP_409_CONFLICT,
                                content={"error": "personal_dm_conflict"},
                                headers=_NO_STORE_HEADERS,
                            )
                        return Response(
                            status_code=status.HTTP_204_NO_CONTENT,
                            headers=_NO_STORE_HEADERS,
                        )
    except IntegrityError:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": "personal_dm_conflict"},
            headers=_NO_STORE_HEADERS,
        )

    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"error": "personal_dm_conflict"},
        headers=_NO_STORE_HEADERS,
    )


@router.post(
    "/{user_id}/notifications",
    response_model=PersonalDmNotificationOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def enqueue_dm_notification(
    user_id: str,
    body: PersonalDmNotificationInput,
    request: Request,
    response: Response,
    _claims: CoreClaims = Depends(require_scope("personal_dms:notify")),
) -> PersonalDmNotificationOut | JSONResponse:
    """Idempotently enqueue a Core-originated notification into the organizer's Personal DM."""
    response.headers["Cache-Control"] = "no-store"
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    now = clock()

    async with session_factory() as session:
        async with session.begin():
            dm = (
                await session.execute(select(PersonalDm).where(PersonalDm.user_id == user_id))
            ).scalar_one_or_none()
            if dm is None:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"error": "personal_dm_not_found"},
                    headers=_NO_STORE_HEADERS,
                )

            run_id = await enqueue_personal_dm_notification(
                session,
                user_id,
                idempotency_key=body.idempotency_key,
                headline=body.headline,
                body=body.body,
                severity=body.severity,
                scheduled_action_id=(
                    str(body.scheduled_action_id) if body.scheduled_action_id is not None else None
                ),
                activity_id=body.activity_id,
                suggestions=[{"label": s.label, "message": s.message} for s in body.suggestions],
                now=now,
            )
            if run_id is None:
                existing_owner = (
                    await session.execute(
                        select(Run.personal_dm_user_id).where(
                            Run.dedupe_key == f"dm_notify:{body.idempotency_key}"
                        )
                    )
                ).scalar_one_or_none()
                if existing_owner is not None and existing_owner != user_id:
                    return JSONResponse(
                        status_code=status.HTTP_409_CONFLICT,
                        content={"error": "idempotency_conflict"},
                        headers=_NO_STORE_HEADERS,
                    )
                response.status_code = status.HTTP_200_OK

    return PersonalDmNotificationOut(status="queued", idempotency_key=body.idempotency_key)


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_personal_dm(
    user_id: str,
    request: Request,
    _claims: CoreClaims = Depends(require_scope("personal_dms:write")),
) -> Response:
    """Idempotently remove a Personal DM registration and cancel pending runs & open proposals."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    now = clock()

    async with session_factory() as session:
        async with session.begin():
            await cancel_open_proposals_for_removed_dm(session, user_id, now=now)
            await cancel_pending_personal_dm_runs(session, user_id, now=now)
            await session.execute(delete(PersonalDm).where(PersonalDm.user_id == user_id))

    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE_HEADERS)
