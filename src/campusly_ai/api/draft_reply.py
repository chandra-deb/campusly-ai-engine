"""Core -> AI synchronous DM Draft Reply endpoint (POST /v1/draft-reply)."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.agents.context import DraftTurn, LedGroupSummary
from campusly_ai.agents.draft_reply import (
    DraftResyncInProgressError,
    DraftScopeError,
    generate_draft_reply,
)
from campusly_ai.agents.gateway import ModelError, ModelGateway
from campusly_ai.api.groups import AuthError, require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.core.client import CoreClient, CoreUnavailable
from campusly_ai.metrics import METRICS
from campusly_ai.settings import Settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1", tags=["Draft Reply"])


class DraftRecentTurnInput(BaseModel):
    """One recent DM turn supplied by Core on behalf of the authenticated leader."""

    model_config = ConfigDict(extra="forbid")

    sender_role: Literal["student", "leader"]
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("text")
    @classmethod
    def _strip_nonblank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned


class LedGroupInput(BaseModel):
    """One active assistant-enabled group the authenticated leader manages."""

    model_config = ConfigDict(extra="forbid")

    group_id: str = Field(min_length=1, max_length=128)
    org_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    activity_ids: list[int] = Field(default_factory=list, max_length=20)

    @field_validator("activity_ids")
    @classmethod
    def _positive_activity_ids(cls, value: list[int]) -> list[int]:
        for aid in value:
            if aid < 1:
                raise ValueError("activity_ids must contain positive integers")
        return list(dict.fromkeys(value))


class DraftReplyInput(BaseModel):
    """Strict request body for POST /v1/draft-reply."""

    model_config = ConfigDict(extra="forbid")

    message_text: str = Field(min_length=1, max_length=2000)
    recent_messages: list[DraftRecentTurnInput] = Field(default_factory=list, max_length=10)
    led_groups: list[LedGroupInput] = Field(min_length=1, max_length=50)
    activity_id: int | None = Field(default=None, ge=1)

    @field_validator("message_text")
    @classmethod
    def _strip_message_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("message_text must not be blank")
        return cleaned

    @field_validator("led_groups")
    @classmethod
    def _unique_led_group_ids(cls, value: list[LedGroupInput]) -> list[LedGroupInput]:
        seen: set[str] = set()
        for item in value:
            if item.group_id in seen:
                raise ValueError("led_groups must not contain duplicate group_id entries")
            seen.add(item.group_id)
        return value


class DraftSourceOut(BaseModel):
    """Sanitized source entry returned for a DM draft (no messageId or author_sub)."""

    kind: Literal["activity", "knowledge"]
    label: str
    activity_id: int | None = None
    group_id: str | None = None


class DraftReplyOut(BaseModel):
    """Response body for POST /v1/draft-reply."""

    outcome: Literal[
        "answer",
        "undecided",
        "confirming",
        "public-only",
        "ambiguous",
        "unanswered",
        "decline",
    ]
    draft_text: str | None
    note: str | None
    source_label: str
    sources: list[DraftSourceOut]
    topic: str
    activity_id: int | None
    can_save_to_knowledge: bool


class ActorRateLimiter:
    """In-memory per-actor sliding-window limiter with periodic stale-bucket eviction."""

    def __init__(self, *, window_seconds: int = 60) -> None:
        self._window = timedelta(seconds=window_seconds)
        self._hits: dict[str, deque[datetime]] = {}
        self._last_prune: datetime | None = None

    def _prune_stale(self, *, now: datetime) -> None:
        cutoff = now - self._window
        stale_actors: list[str] = []
        for actor, bucket in self._hits.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale_actors.append(actor)
        for actor in stale_actors:
            del self._hits[actor]
        self._last_prune = now

    def allow(self, actor_id: str, *, now: datetime, limit: int) -> bool:
        if self._last_prune is None or (now - self._last_prune) >= self._window:
            self._prune_stale(now=now)

        cutoff = now - self._window
        bucket = self._hits.get(actor_id)
        if bucket is not None:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            return True

        self._hits[actor_id] = deque([now])
        return True


_NO_STORE_HEADERS = {"Cache-Control": "no-store"}


@router.post("/draft-reply", response_model=DraftReplyOut)
async def create_draft_reply(
    body: DraftReplyInput,
    request: Request,
    response: Response,
    claims: CoreClaims = Depends(require_scope("drafts:write")),
) -> DraftReplyOut | JSONResponse:
    """Draft a grounded private DM reply strictly within the leader's verified org/group scope."""
    response.headers["Cache-Control"] = "no-store"
    actor_id = claims.actor_id.strip() if claims.actor_id else ""
    if not actor_id:
        raise AuthError(status.HTTP_401_UNAUTHORIZED, "unauthorized")

    settings: Settings = request.app.state.settings
    clock: Callable[[], datetime] = request.app.state.clock
    now = clock()

    core: CoreClient | None = request.app.state.core_client
    gateway: ModelGateway | None = request.app.state.model_gateway
    if core is None or gateway is None:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": "draft_unavailable"},
            headers=_NO_STORE_HEADERS,
        )

    in_flight: int = request.app.state.draft_in_flight
    if in_flight >= settings.draft_reply_max_concurrency:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": "assistant_busy"},
            headers=_NO_STORE_HEADERS,
        )

    rate_limiter: ActorRateLimiter = request.app.state.draft_rate_limiter
    if not rate_limiter.allow(actor_id, now=now, limit=settings.draft_reply_per_minute):
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error": "rate_limited"},
            headers=_NO_STORE_HEADERS,
        )

    request.app.state.draft_in_flight = in_flight + 1
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    try:
        result = await generate_draft_reply(
            session_factory=session_factory,
            core=core,
            gateway=gateway,
            leader_sub=actor_id,
            led_groups=[
                LedGroupSummary(
                    group_id=g.group_id,
                    org_id=g.org_id,
                    name=g.name,
                    activity_ids=list(g.activity_ids),
                )
                for g in body.led_groups
            ],
            message_text=body.message_text,
            recent_messages=[
                DraftTurn(sender_role=m.sender_role, text=m.text) for m in body.recent_messages
            ],
            activity_id=body.activity_id,
        )
    except DraftScopeError as exc:
        logger.warning("draft_reply_scope_rejected code=%s", exc.code)
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": exc.code},
            headers=_NO_STORE_HEADERS,
        )
    except DraftResyncInProgressError as exc:
        logger.warning("draft_reply_unavailable reason=%s", exc.reason)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": "draft_unavailable"},
            headers=_NO_STORE_HEADERS,
        )
    except (CoreUnavailable, ModelError, TimeoutError) as exc:
        logger.warning("draft_reply_unavailable error=%s", type(exc).__name__)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": "draft_unavailable"},
            headers=_NO_STORE_HEADERS,
        )
    finally:
        request.app.state.draft_in_flight = max(0, request.app.state.draft_in_flight - 1)

    METRICS.inc("campusly_ai_draft_replies_total")
    return DraftReplyOut(
        outcome=result.outcome.value,
        draft_text=result.draft_text,
        note=result.note,
        source_label=result.source_label,
        sources=[
            DraftSourceOut(
                kind=s.kind,
                label=s.label,
                activity_id=s.activity_id,
                group_id=s.group_id,
            )
            for s in result.sources
        ],
        topic=result.topic,
        activity_id=result.activity_id,
        can_save_to_knowledge=result.can_save_to_knowledge,
    )
