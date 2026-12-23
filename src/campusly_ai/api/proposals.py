"""Core -> AI V2 Proposal hydration & 3-step decision endpoints (/v1/proposals/{proposal_id})."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.groups import AuthError, require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.core.v2_models import (
    BeginDecisionOut,
    ProposalDetailOut,
    ProposalErrorOut,
    ProposalExecutionResultOut,
    ProposalVariant,
)
from campusly_ai.proposals.store import (
    ProposalConflictError,
    ProposalNotFoundError,
    ProposalValidationError,
    begin_proposal_decision,
    finalize_proposal_decision,
    get_proposal_detail,
)

router = APIRouter(prefix="/v1/proposals", tags=["Proposals"])

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


class BeginDecisionInput(BaseModel):
    """Strict request body for POST /v1/proposals/{proposal_id}/begin-decision."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    decision: Literal["approve", "cancel"]
    variant: ProposalVariant | None = None

    @model_validator(mode="after")
    def _validate_variant(self) -> BeginDecisionInput:
        if self.decision == "approve" and self.variant is None:
            raise ValueError("'variant' is required when decision is 'approve'")
        if self.decision == "cancel" and self.variant is not None:
            raise ValueError("'variant' must be omitted or null when decision is 'cancel'")
        return self


class FinalizeDecisionInput(BaseModel):
    """Strict request body for POST /v1/proposals/{proposal_id}/finalize-decision."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    decision: Literal["approve", "cancel"]
    variant: ProposalVariant | None = None
    receipt_id: UUID
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_status: Literal["succeeded", "failed", "cancelled"]
    execution_result: ProposalExecutionResultOut | None = None
    error: ProposalErrorOut | None = None
    revert_to_pending: bool = False

    @model_validator(mode="after")
    def _validate_consistency(self) -> FinalizeDecisionInput:
        if self.revert_to_pending:
            if self.decision != "approve" or self.execution_status != "failed":
                raise ValueError(
                    "'revert_to_pending' is only valid when decision='approve' and "
                    "execution_status='failed'"
                )
        if self.decision == "cancel":
            if self.execution_status != "cancelled":
                raise ValueError("decision='cancel' requires execution_status='cancelled'")
            if self.variant is not None:
                raise ValueError("'variant' must be omitted or null when decision='cancel'")
        else:
            if self.execution_status == "cancelled":
                raise ValueError("decision='approve' cannot have execution_status='cancelled'")
            if self.variant is None:
                raise ValueError("'variant' is required when decision='approve'")
        return self


def _require_actor(claims: CoreClaims) -> str:
    actor_id = claims.actor_id.strip() if claims.actor_id else ""
    if not actor_id:
        raise AuthError(status.HTTP_401_UNAUTHORIZED, "unauthorized")
    return actor_id


def _parse_proposal_uuid(raw: str) -> UUID | None:
    try:
        return UUID(raw)
    except (ValueError, TypeError):
        return None


@router.get("/{proposal_id}", response_model=ProposalDetailOut)
async def get_proposal(
    proposal_id: str,
    request: Request,
    response: Response,
    revision: int | None = Query(default=None, ge=1),
    claims: CoreClaims = Depends(require_scope("proposals:read")),
) -> ProposalDetailOut | JSONResponse:
    """Hydrate a proposal owned by `claims.actor_id` (404 for unknown or foreign owner)."""
    response.headers["Cache-Control"] = "no-store"
    actor_id = _require_actor(claims)

    pid = _parse_proposal_uuid(proposal_id)
    if pid is None:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "proposal_not_found"},
            headers=_NO_STORE_HEADERS,
        )

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    detail = await get_proposal_detail(
        session_factory,
        pid,
        actor_id=actor_id,
        revision=revision,
        now=clock(),
    )
    if detail is None:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "proposal_not_found"},
            headers=_NO_STORE_HEADERS,
        )
    return detail


@router.post("/{proposal_id}/begin-decision", response_model=BeginDecisionOut)
async def begin_decision(
    proposal_id: str,
    body: BeginDecisionInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("proposals:write")),
) -> BeginDecisionOut | JSONResponse:
    """Atomically lock `(proposal_id, revision)` to `executing` (or mark `cancelled`)."""
    response.headers["Cache-Control"] = "no-store"
    actor_id = _require_actor(claims)

    pid = _parse_proposal_uuid(proposal_id)
    if pid is None:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "proposal_not_found"},
            headers=_NO_STORE_HEADERS,
        )

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    try:
        return await begin_proposal_decision(
            session_factory,
            pid,
            actor_id=actor_id,
            revision=body.revision,
            decision=body.decision,
            variant=body.variant,
            now=clock(),
        )
    except ProposalNotFoundError:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "proposal_not_found"},
            headers=_NO_STORE_HEADERS,
        )
    except ProposalConflictError as exc:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": exc.code, "message": exc.message},
            headers=_NO_STORE_HEADERS,
        )


@router.post("/{proposal_id}/finalize-decision", response_model=ProposalDetailOut)
async def finalize_decision(
    proposal_id: str,
    body: FinalizeDecisionInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("proposals:write")),
) -> ProposalDetailOut | JSONResponse:
    """Idempotently commit Core's authoritative receipt and enqueue concise DM confirmation."""
    response.headers["Cache-Control"] = "no-store"
    actor_id = _require_actor(claims)

    pid = _parse_proposal_uuid(proposal_id)
    if pid is None:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "proposal_not_found"},
            headers=_NO_STORE_HEADERS,
        )

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    try:
        return await finalize_proposal_decision(
            session_factory,
            pid,
            actor_id=actor_id,
            revision=body.revision,
            decision=body.decision,
            variant=body.variant,
            receipt_id=body.receipt_id,
            content_hash=body.content_hash,
            execution_status=body.execution_status,
            execution_result=body.execution_result,
            error=body.error,
            revert_to_pending=body.revert_to_pending,
            now=clock(),
        )
    except ProposalNotFoundError:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "proposal_not_found"},
            headers=_NO_STORE_HEADERS,
        )
    except ProposalConflictError as exc:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": exc.code, "message": exc.message},
            headers=_NO_STORE_HEADERS,
        )
    except ProposalValidationError as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": exc.code, "message": exc.message},
            headers=_NO_STORE_HEADERS,
        )
