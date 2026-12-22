"""Core -> AI activity-edit conflict re-check trigger endpoint."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from fastapi import APIRouter, Depends, Path, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from campusly_ai.api.groups import require_scope
from campusly_ai.auth.core_tokens import CoreClaims
from campusly_ai.db.models import Escalation, Group, KnowledgeItem
from campusly_ai.execution.queue import enqueue_activity_recheck
from campusly_ai.metrics import METRICS
from campusly_ai.settings import Settings

router = APIRouter(prefix="/v1/activities", tags=["Activities"])


class RecheckActivityInput(BaseModel):
    """Strict body for POST /v1/activities/{activity_id}/recheck-conflicts."""

    model_config = ConfigDict(extra="forbid")

    org_id: str = Field(min_length=1, max_length=128)
    group_ids: list[str] = Field(default_factory=list, max_length=200)
    reason: str = Field(default="activity_updated", min_length=1, max_length=64)
    activity_version: str | None = Field(default=None, max_length=64)

    @field_validator("org_id", "reason")
    @classmethod
    def _nonblank_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned

    @field_validator("activity_version")
    @classmethod
    def _strip_optional_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("activity_version must not be blank when provided")
        return cleaned


class RecheckActivityOut(BaseModel):
    """Immediate 202 response enumerating groups queued for conflict re-check."""

    activity_id: int
    enqueued_group_ids: list[str]


@router.post(
    "/{activity_id}/recheck-conflicts",
    response_model=RecheckActivityOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def recheck_activity_conflicts(
    body: RecheckActivityInput,
    request: Request,
    activity_id: int = Path(ge=1),
    _claims: CoreClaims = Depends(require_scope("activities:recheck")),
) -> RecheckActivityOut:
    """Enqueue coalesced conflict re-checks for affected groups in `body.org_id`."""
    session_factory: async_sessionmaker[AsyncSession] = request.app.state.session_factory
    settings: Settings = request.app.state.settings
    clock: Callable[[], datetime] = request.app.state.clock
    now = clock()

    candidate_gids = list(dict.fromkeys(g.strip() for g in body.group_ids if g.strip()))
    enqueued: list[str] = []

    async with session_factory() as session:
        async with session.begin():
            target_ids: set[str] = set()

            if candidate_gids:
                explicit_rows = (
                    await session.execute(
                        select(Group.id).where(
                            Group.id.in_(candidate_gids),
                            Group.org_id == body.org_id,
                            Group.mode != "off",
                        )
                    )
                ).scalars()
                target_ids.update(explicit_rows.all())

            # Also include any active group in the same org with active knowledge items
            # or open conflicts referencing this activity_id (catches unlinked groups too).
            knowledge_groups = (
                await session.execute(
                    select(KnowledgeItem.group_id)
                    .join(Group, Group.id == KnowledgeItem.group_id)
                    .where(
                        Group.org_id == body.org_id,
                        Group.mode != "off",
                        KnowledgeItem.org_id == body.org_id,
                        KnowledgeItem.activity_id == activity_id,
                        KnowledgeItem.superseded_by.is_(None),
                        KnowledgeItem.removed_at.is_(None),
                    )
                    .distinct()
                )
            ).scalars()
            target_ids.update(knowledge_groups.all())

            conflict_groups = (
                await session.execute(
                    select(Escalation.group_id)
                    .join(Group, Group.id == Escalation.group_id)
                    .where(
                        Group.org_id == body.org_id,
                        Group.mode != "off",
                        Escalation.kind == "conflict",
                        Escalation.status == "open",
                        Escalation.activity_id == activity_id,
                    )
                    .distinct()
                )
            ).scalars()
            target_ids.update(conflict_groups.all())

            for gid in sorted(target_ids):
                await enqueue_activity_recheck(
                    session,
                    gid,
                    activity_id,
                    reason=body.reason.strip(),
                    activity_version=body.activity_version,
                    now=now,
                    coalesce_seconds=settings.recheck_coalesce_seconds,
                )
                enqueued.append(gid)

    if enqueued:
        METRICS.inc("campusly_ai_activity_rechecks_enqueued_total", len(enqueued))
    return RecheckActivityOut(activity_id=activity_id, enqueued_group_ids=enqueued)
