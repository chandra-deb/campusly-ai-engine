"""Core -> AI group registration and assistant settings endpoints (/v1/groups/{group_id})."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.auth.core_tokens import CoreClaims, InvalidCoreToken, verify_core_token
from campusly_ai.db.models import Group, PersonalDm

router = APIRouter(prefix="/v1/groups", tags=["Groups"])

GroupMode = Literal["auto", "mention_only", "off"]


class RegisterGroupInput(BaseModel):
    """Strict body for PUT /v1/groups/{group_id}."""

    model_config = ConfigDict(extra="forbid")

    org_id: str = Field(min_length=1, max_length=128)
    conversation_id: UUID
    agent_sub: str = Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")
    agent_joined_seq: int = Field(default=0, ge=0)
    mode: GroupMode = "auto"


class GroupSettingsOut(BaseModel):
    """Response body for GET/PATCH /v1/groups/{group_id}/settings."""

    group_id: str
    mode: GroupMode
    paused_until: datetime | None
    is_paused: bool


class UpdateGroupSettingsInput(BaseModel):
    """Strict body for PATCH /v1/groups/{group_id}/settings."""

    model_config = ConfigDict(extra="forbid")

    mode: GroupMode | None = None
    paused_until: datetime | None = None

    @model_validator(mode="after")
    def _validate_patch(self) -> UpdateGroupSettingsInput:
        if not (self.model_fields_set & {"mode", "paused_until"}):
            raise ValueError("at least one of 'mode' or 'paused_until' must be provided")
        if "mode" in self.model_fields_set and self.mode is None:
            raise ValueError("'mode' cannot be null")
        if self.paused_until is not None:
            if self.paused_until.tzinfo is None:
                raise ValueError("'paused_until' must include a timezone offset")
            self.paused_until = self.paused_until.astimezone(UTC)
        return self


class AuthError(Exception):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


def require_scope(scope: str) -> Callable[[Request], CoreClaims]:
    """Build a FastAPI dependency verifying Core -> AI Ed25519 JWT and required scope."""

    def dependency(request: Request) -> CoreClaims:
        auth_header = request.headers.get("authorization")
        if not auth_header or not auth_header.startswith("Bearer "):
            raise AuthError(status.HTTP_401_UNAUTHORIZED, "unauthorized")
        raw_token = auth_header[7:].strip()
        if not raw_token:
            raise AuthError(status.HTTP_401_UNAUTHORIZED, "unauthorized")

        settings = request.app.state.settings
        core_keys = request.app.state.core_keys
        clock: Callable[[], datetime] = request.app.state.clock
        try:
            claims = verify_core_token(
                raw_token,
                keys=core_keys,
                issuer=settings.core_jwt_issuer,
                now=clock(),
            )
        except InvalidCoreToken as exc:
            raise AuthError(status.HTTP_401_UNAUTHORIZED, "unauthorized") from exc

        if scope not in claims.scopes:
            raise AuthError(status.HTTP_403_FORBIDDEN, "forbidden")
        return claims

    return dependency


def _to_settings_out(group: Group, *, now: datetime) -> GroupSettingsOut:
    mode = cast(GroupMode, group.mode)
    is_paused = group.paused_until is not None and group.paused_until > now
    return GroupSettingsOut(
        group_id=group.id,
        mode=mode,
        paused_until=group.paused_until,
        is_paused=is_paused,
    )


@router.put("/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def register_group(
    group_id: str,
    body: RegisterGroupInput,
    request: Request,
    _claims: CoreClaims = Depends(require_scope("groups:write")),
) -> Response:
    """Idempotently register a group's assistant binding (safe under concurrent Core workers)."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    try:
        for _ in range(2):
            async with session_factory() as session:
                async with session.begin():
                    await session.execute(
                        text("SELECT pg_advisory_xact_lock(hashtext(:cid))"),
                        {"cid": str(body.conversation_id)},
                    )
                    conflict_dm = (
                        await session.execute(
                            select(PersonalDm.user_id).where(
                                PersonalDm.conversation_id == body.conversation_id
                            )
                        )
                    ).scalar_one_or_none()
                    if conflict_dm is not None:
                        return JSONResponse(
                            status_code=status.HTTP_409_CONFLICT,
                            content={"error": "group_conflict"},
                        )

                    insert_stmt = (
                        pg_insert(Group)
                        .values(
                            id=group_id,
                            org_id=body.org_id,
                            conversation_id=body.conversation_id,
                            agent_sub=body.agent_sub,
                            agent_joined_seq=body.agent_joined_seq,
                            cursor_seq=body.agent_joined_seq,
                            mode=body.mode,
                            created_at=clock(),
                        )
                        .on_conflict_do_nothing(index_elements=[Group.id])
                        .returning(Group.id)
                    )
                    inserted = (await session.execute(insert_stmt)).scalar_one_or_none()
                    if inserted is not None:
                        return Response(status_code=status.HTTP_204_NO_CONTENT)

                    existing = (
                        await session.execute(
                            select(Group).where(Group.id == group_id).with_for_update()
                        )
                    ).scalar_one_or_none()
                    if existing is not None:
                        if (
                            existing.org_id != body.org_id
                            or existing.conversation_id != body.conversation_id
                            or existing.agent_sub != body.agent_sub
                        ):
                            return JSONResponse(
                                status_code=status.HTTP_409_CONFLICT,
                                content={"error": "group_conflict"},
                            )
                        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except IntegrityError:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": "group_conflict"},
        )
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT,
        content={"error": "group_conflict"},
    )


@router.delete("/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_group(
    group_id: str,
    request: Request,
    _claims: CoreClaims = Depends(require_scope("groups:write")),
) -> Response:
    """Idempotently remove a group and cascade its runs, knowledge, and escalations."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        async with session.begin():
            await session.execute(delete(Group).where(Group.id == group_id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{group_id}/settings", response_model=GroupSettingsOut)
async def get_group_settings(
    group_id: str,
    request: Request,
    _claims: CoreClaims = Depends(require_scope("groups:read")),
) -> GroupSettingsOut | JSONResponse:
    """Read a group's current assistant mode and temporary pause window."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    async with session_factory() as session:
        group = (
            await session.execute(select(Group).where(Group.id == group_id))
        ).scalar_one_or_none()
    if group is None:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND, content={"error": "group_not_found"}
        )
    return _to_settings_out(group, now=clock())


@router.patch("/{group_id}/settings", response_model=GroupSettingsOut)
async def update_group_settings(
    group_id: str,
    body: UpdateGroupSettingsInput,
    request: Request,
    _claims: CoreClaims = Depends(require_scope("groups:write")),
) -> GroupSettingsOut | JSONResponse:
    """Update a group's assistant mode and/or temporary pause timestamp."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    async with session_factory() as session:
        async with session.begin():
            group = (
                await session.execute(select(Group).where(Group.id == group_id).with_for_update())
            ).scalar_one_or_none()
            if group is None:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND, content={"error": "group_not_found"}
                )
            if "mode" in body.model_fields_set and body.mode is not None:
                group.mode = body.mode
            if "paused_until" in body.model_fields_set:
                group.paused_until = body.paused_until
            await session.flush()
            return _to_settings_out(group, now=clock())
