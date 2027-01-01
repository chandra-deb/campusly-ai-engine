"""Core -> AI V2 Proposal hydration & 3-step decision endpoints (/v1/proposals/{proposal_id})."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.groups import AuthError, require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.core.v2_models import (
    BeginDecisionOut,
    HydratedEntities,
    ProposalDecisionOverrides,
    ProposalDetailOut,
    ProposalErrorOut,
    ProposalExecutionResultOut,
    ProposalVariant,
    normalize_decision_overrides,
)
from campusly_ai.proposals.store import (
    MEMBER_REQUEST_OPEN_LIMIT,
    PersonalDmNotFoundError,
    ProposalConflictError,
    ProposalForbiddenError,
    ProposalNotFoundError,
    ProposalValidationError,
    begin_proposal_decision,
    count_open_member_requests,
    create_member_request_proposal,
    finalize_proposal_decision,
    get_proposal_detail,
    patch_proposal_draft,
)
from campusly_ai.settings import Settings

router = APIRouter(prefix="/v1/proposals", tags=["Proposals"])

_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


class BeginDecisionInput(BaseModel):
    """Strict request body for POST /v1/proposals/{proposal_id}/begin-decision."""

    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1)
    decision: Literal["approve", "cancel"]
    variant: ProposalVariant | None = None
    overrides: ProposalDecisionOverrides | None = None

    @model_validator(mode="after")
    def _validate_variant(self) -> BeginDecisionInput:
        if self.decision == "approve" and self.variant is None:
            raise ValueError("'variant' is required when decision is 'approve'")
        if self.decision == "cancel" and self.variant is not None:
            raise ValueError("'variant' must be omitted or null when decision is 'cancel'")
        if self.decision == "cancel" and self.overrides is not None:
            raise ValueError("'overrides' is only allowed when decision is 'approve'")
        self.overrides = normalize_decision_overrides(self.overrides)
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


class CreateMemberRequestProposalInput(BaseModel):
    """Strict request body for POST /v1/proposals/member-request."""

    model_config = ConfigDict(extra="forbid")

    source_proposal_id: str = Field(min_length=1, max_length=128)
    owner_user_id: str = Field(min_length=1, max_length=128)
    conversation_id: UUID
    org_id: int = Field(ge=1)
    org_name: str = Field(default="", max_length=255)
    requested_by_user_id: str = Field(min_length=1, max_length=128)
    requested_by_name: str = Field(min_length=1, max_length=128)
    request_reason: str = Field(min_length=1, max_length=500)
    kind: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(min_length=1, max_length=240)
    actions: list[dict[str, Any]] = Field(min_length=1, max_length=10)
    allowed_variants: list[ProposalVariant] = Field(min_length=1)
    preferred_variant: ProposalVariant
    expected_versions: dict[str, str] = Field(default_factory=dict)
    hydrated_entities: HydratedEntities = Field(default_factory=HydratedEntities)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_member_request(self) -> CreateMemberRequestProposalInput:
        for attr in (
            "source_proposal_id",
            "owner_user_id",
            "requested_by_user_id",
            "requested_by_name",
            "request_reason",
            "kind",
            "title",
            "summary",
        ):
            val = getattr(self, attr).strip()
            if not val:
                raise ValueError(f"'{attr}' must not be blank")
            setattr(self, attr, val)
        self.org_name = self.org_name.strip()
        if self.preferred_variant not in self.allowed_variants:
            raise ValueError("'preferred_variant' must be included in 'allowed_variants'")
        return self


class OpenMemberRequestCountOut(BaseModel):
    """Response body for GET /v1/proposals/member-requests/open-count."""

    model_config = ConfigDict(extra="forbid")

    org_id: int
    requested_by_user_id: str
    open_count: int
    limit: int


class PatchProposalDraftInput(BaseModel):
    """Strict request body for PATCH /v1/proposals/{proposal_id}/draft."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    actions: list[dict[str, Any]] = Field(min_length=1, max_length=10)
    allowed_variants: list[ProposalVariant] = Field(min_length=1)
    preferred_variant: ProposalVariant
    publish_blockers: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    expected_versions: dict[str, str] = Field(default_factory=dict)
    hydrated_entities: HydratedEntities = Field(default_factory=HydratedEntities)
    reset_to_ai_baseline: bool = False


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


@router.get("/member-requests/open-count", response_model=OpenMemberRequestCountOut)
async def get_open_member_request_count(
    request: Request,
    response: Response,
    org_id: int = Query(ge=1),
    requested_by_user_id: str = Query(min_length=1, max_length=128),
    _claims: CoreClaims = Depends(require_scope("proposals:read")),
) -> OpenMemberRequestCountOut | JSONResponse:
    """Return read-only count of open non-expired member requests for `(org_id, requester)`."""
    response.headers["Cache-Control"] = "no-store"
    cleaned_requester = requested_by_user_id.strip()
    if not cleaned_requester:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": "invalid_requester"},
            headers=_NO_STORE_HEADERS,
        )
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    open_count = await count_open_member_requests(
        session_factory,
        org_id=org_id,
        requested_by_user_id=cleaned_requester,
        now=clock(),
    )
    return OpenMemberRequestCountOut(
        org_id=org_id,
        requested_by_user_id=cleaned_requester,
        open_count=open_count,
        limit=MEMBER_REQUEST_OPEN_LIMIT,
    )


@router.post(
    "/member-request",
    response_model=ProposalDetailOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_member_request(
    body: CreateMemberRequestProposalInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("proposals:write")),
) -> ProposalDetailOut | JSONResponse:
    """Create an independent `origin='member_request'` proposal for the org Real President."""
    response.headers["Cache-Control"] = "no-store"
    actor_id = _require_actor(claims)
    if actor_id != body.requested_by_user_id:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"error": "actor_mismatch"},
            headers=_NO_STORE_HEADERS,
        )

    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    clock: Callable[[], datetime] = request.app.state.clock
    settings: Settings = request.app.state.settings
    try:
        detail, created = await create_member_request_proposal(
            session_factory,
            source_proposal_id=body.source_proposal_id,
            owner_user_id=body.owner_user_id,
            conversation_id=body.conversation_id,
            org_id=body.org_id,
            org_name=body.org_name,
            requested_by_user_id=body.requested_by_user_id,
            requested_by_name=body.requested_by_name,
            request_reason=body.request_reason,
            kind=body.kind,
            title=body.title,
            summary=body.summary,
            actions=body.actions,
            allowed_variants=body.allowed_variants,
            preferred_variant=body.preferred_variant,
            expected_versions=body.expected_versions,
            hydrated_entities=body.hydrated_entities,
            warnings=body.warnings,
            ttl_hours=settings.proposal_ttl_hours,
            tz_name=settings.default_timezone,
            scheduler_slice1_enabled=settings.scheduler_slice1_enabled,
            now=clock(),
        )
    except PersonalDmNotFoundError:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "personal_dm_not_found"},
            headers=_NO_STORE_HEADERS,
        )
    except ProposalConflictError as exc:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": exc.code, "message": exc.message},
            headers=_NO_STORE_HEADERS,
        )
    except (ValueError, ValidationError) as exc:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"error": "invalid_actions", "message": str(exc)},
            headers=_NO_STORE_HEADERS,
        )
    if not created:
        response.status_code = status.HTTP_200_OK
    return detail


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


@router.patch("/{proposal_id}/draft", response_model=ProposalDetailOut)
async def patch_draft(
    proposal_id: str,
    body: PatchProposalDraftInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("proposals:write")),
) -> ProposalDetailOut | JSONResponse:
    """Append an immutable pointerless revision (`rN+1`) for a direct user draft edit."""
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
    settings: Settings = request.app.state.settings
    try:
        return await patch_proposal_draft(
            session_factory,
            pid,
            actor_id=actor_id,
            expected_revision=body.expected_revision,
            actions=body.actions,
            allowed_variants=body.allowed_variants,
            preferred_variant=body.preferred_variant,
            publish_blockers=body.publish_blockers,
            warnings=body.warnings,
            expected_versions=body.expected_versions,
            hydrated_entities=body.hydrated_entities,
            reset_to_ai_baseline=body.reset_to_ai_baseline,
            tz_name=settings.default_timezone,
            scheduler_slice1_enabled=settings.scheduler_slice1_enabled,
            now=clock(),
        )
    except ProposalNotFoundError:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "proposal_not_found"},
            headers=_NO_STORE_HEADERS,
        )
    except ProposalForbiddenError as exc:
        return JSONResponse(
            status_code=status.HTTP_403_FORBIDDEN,
            content={"error": exc.code, "message": exc.message},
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
