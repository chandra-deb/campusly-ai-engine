"""Core -> AI group registration endpoints (/v1/groups/{group_id})."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.auth.core_tokens import CoreClaims, InvalidCoreToken, verify_core_token
from campusly_ai.db.models import Group

router = APIRouter(prefix="/v1/groups", tags=["Groups"])


class RegisterGroupInput(BaseModel):
    """Strict body for PUT /v1/groups/{group_id}."""

    model_config = ConfigDict(extra="forbid")

    org_id: str = Field(min_length=1, max_length=128)
    conversation_id: UUID
    agent_sub: str = Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")
    agent_joined_seq: int = Field(default=0, ge=0)
    mode: Literal["auto", "mention_only", "off"] = "auto"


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


@router.put("/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
async def register_group(
    group_id: str,
    body: RegisterGroupInput,
    request: Request,
    _claims: CoreClaims = Depends(require_scope("groups:write")),
) -> Response:
    """Idempotently register a group's assistant binding."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    async with session_factory() as session:
        async with session.begin():
            existing = (
                await session.execute(select(Group).where(Group.id == group_id).with_for_update())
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

            conflict_conv = (
                await session.execute(
                    select(Group.id).where(Group.conversation_id == body.conversation_id)
                )
            ).scalar_one_or_none()
            if conflict_conv is not None:
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={"error": "group_conflict"},
                )

            session.add(
                Group(
                    id=group_id,
                    org_id=body.org_id,
                    conversation_id=body.conversation_id,
                    agent_sub=body.agent_sub,
                    agent_joined_seq=body.agent_joined_seq,
                    cursor_seq=body.agent_joined_seq,
                    mode=body.mode,
                    created_at=datetime.now(UTC),
                )
            )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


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
