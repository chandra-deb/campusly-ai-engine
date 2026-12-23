"""Core -> AI V2 Personal Assistant DM lifecycle endpoints (/v1/personal-dms/{user_id})."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.groups import require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.db.models import Group, PersonalDm, Proposal, ProposalRevision
from campusly_ai.execution.queue import cancel_pending_personal_dm_runs
from campusly_ai.metrics import METRICS

router = APIRouter(prefix="/v1/personal-dms", tags=["Personal DMs"])

_USER_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,124}$")
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


class RegisterPersonalDmInput(BaseModel):
    """Strict body for PUT /v1/personal-dms/{user_id}."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: UUID
    agent_sub: str = Field(pattern=r"^pa-[A-Za-z0-9._-]{1,124}$")
    agent_joined_seq: int = Field(default=0, ge=0)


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
            open_proposals = list(
                (
                    await session.execute(
                        select(Proposal)
                        .where(
                            Proposal.owner_user_id == user_id,
                            Proposal.status == "pending_approval",
                        )
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            for prop in open_proposals:
                prop.status = "cancelled"
                prop.decision = "cancel"
                prop.decided_variant = None
                prop.decided_at = now
                prop.updated_at = now
                await session.execute(
                    update(ProposalRevision)
                    .where(
                        ProposalRevision.proposal_id == prop.id,
                        ProposalRevision.revision == prop.current_revision,
                        ProposalRevision.status == "pending_approval",
                    )
                    .values(status="cancelled")
                )
                METRICS.inc("campusly_ai_proposals_cancelled_total")

            await cancel_pending_personal_dm_runs(session, user_id, now=now)
            await session.execute(delete(PersonalDm).where(PersonalDm.user_id == user_id))

    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE_HEADERS)
