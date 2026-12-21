"""Local development demo Core AI-tools server for live manual testing in cams-h5.

Serves the exact `/ai-tools/v1/*` contract seeded with realistic Campusly demo
activities (Code Sprint 2026, Code Sprint Finals, Debate Cup) so you can run
`campusly-ai-engine` + real DeepSeek V4.1 Flash against your live local
`campusly-messaging` + `cams-h5` stack before CAMS Core AI-tools routes land.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query, Response, status
from pydantic import BaseModel

from campusly_ai.core.models import ActivitySession, GroupContext, Leader, PublicActivity


def default_demo_activities() -> list[PublicActivity]:
    """Seed realistic public activities matching cams-h5 demo scenarios."""
    return [
        PublicActivity(
            id=101,
            org_id="org-cess",
            title="Code Sprint 2026",
            description=(
                "Annual 8-hour CESS hackathon. Bring a laptop with Python 3.12+ installed. "
                "Power strips and Wi-Fi credentials will be provided at check-in. "
                "Lunch and snacks are included for all registered participants."
            ),
            category="Competition",
            status="PUBLISHED",
            sessions=[
                ActivitySession(
                    starts_at=datetime(2026, 12, 26, 9, 0, tzinfo=UTC),
                    ends_at=datetime(2026, 12, 26, 17, 0, tzinfo=UTC),
                    venue="Engineering Hall B201",
                )
            ],
            registration_open=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
            registration_close=datetime(2026, 12, 24, 23, 59, tzinfo=UTC),
            max_participants=200,
            remaining_spots=34,
            has_waitlist=True,
            waitlist_length=0,
            registration_mode="team",
            team_size_min=2,
            team_size_max=4,
            stamp_rules=["2 innovation stamps upon check-in and project submission"],
        ),
        PublicActivity(
            id=102,
            org_id="org-cess",
            title="Code Sprint Finals",
            description="Final demo pitch and awards ceremony for top 10 Code Sprint teams.",
            category="Competition",
            status="PUBLISHED",
            sessions=[
                ActivitySession(
                    starts_at=datetime(2026, 12, 28, 14, 0, tzinfo=UTC),
                    ends_at=datetime(2026, 12, 28, 17, 30, tzinfo=UTC),
                    venue="Main Auditorium A101",
                )
            ],
            registration_open=datetime(2026, 12, 1, 0, 0, tzinfo=UTC),
            registration_close=datetime(2026, 12, 27, 18, 0, tzinfo=UTC),
            max_participants=120,
            remaining_spots=45,
            has_waitlist=False,
            registration_mode="individual",
            stamp_rules=["1 innovation stamp for audience check-in"],
        ),
        PublicActivity(
            id=201,
            org_id="org-debate",
            title="Debate Cup",
            description="Inter-faculty parliamentary debate tournament hosted by Debate Society.",
            category="Debate",
            status="PUBLISHED",
            sessions=[
                ActivitySession(
                    starts_at=datetime(2026, 12, 29, 13, 0, tzinfo=UTC),
                    ends_at=datetime(2026, 12, 29, 18, 0, tzinfo=UTC),
                    venue="Humanities Building C305",
                )
            ],
            registration_open=datetime(2026, 12, 5, 0, 0, tzinfo=UTC),
            registration_close=datetime(2026, 12, 25, 23, 59, tzinfo=UTC),
            max_participants=80,
            remaining_spots=12,
            has_waitlist=True,
            waitlist_length=0,
            registration_mode="team",
            team_size_min=2,
            team_size_max=2,
            stamp_rules=["1 culture stamp upon check-in"],
        ),
    ]


class _NamesBody(BaseModel):
    subs: list[str]


class _NotifyBody(BaseModel):
    kind: str
    message_id: UUID
    summary: str
    idempotency_key: str


class _SeedGroupBody(BaseModel):
    group_id: str
    org_id: str = "org-cess"
    conversation_id: UUID
    leaders: list[Leader] = []
    activity_ids: list[int] = [101]


def create_demo_core_app(config_path: Path | None = None) -> FastAPI:
    """Create a FastAPI demo Core AI-tools stub for local live testing."""
    app = FastAPI(title="Campusly Demo Core AI-Tools", version="0.1.0")
    activities: dict[int, PublicActivity] = {a.id: a for a in default_demo_activities()}
    groups: dict[str, GroupContext] = {}
    names: dict[str, str] = {}
    notifications: list[dict[str, Any]] = []

    if config_path is not None and config_path.exists():
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        for g in raw.get("groups", []):
            ctx = GroupContext.model_validate(g)
            groups[ctx.group_id] = ctx
            for leader in ctx.leaders:
                names[leader.sub] = leader.name
        names.update(raw.get("names", {}))

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/demo/groups", status_code=status.HTTP_204_NO_CONTENT)
    async def upsert_demo_group(body: _SeedGroupBody) -> Response:
        ctx = GroupContext(
            group_id=body.group_id,
            org_id=body.org_id,
            conversation_id=body.conversation_id,
            leaders=body.leaders,
            activity_ids=body.activity_ids,
        )
        groups[ctx.group_id] = ctx
        for leader in ctx.leaders:
            names[leader.sub] = leader.name
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @app.get("/demo/notifications")
    async def list_demo_notifications() -> dict[str, Any]:
        return {"notifications": notifications}

    @app.get("/ai-tools/v1/groups/{group_id}")
    async def get_group(group_id: str) -> dict[str, Any]:
        ctx = groups.get(group_id)
        if ctx is None:
            raise HTTPException(status_code=404, detail="group_not_found")
        return ctx.model_dump(mode="json")

    @app.get("/ai-tools/v1/activities/{activity_id}/public")
    async def get_activity(activity_id: int) -> dict[str, Any]:
        act = activities.get(activity_id)
        if act is None:
            raise HTTPException(status_code=404, detail="activity_not_found")
        return act.model_dump(mode="json")

    @app.get("/ai-tools/v1/activities/search")
    async def search_activities(
        q: str = Query(default=""),
        limit: int = Query(default=5, ge=1, le=20),
    ) -> dict[str, Any]:
        needle = q.strip().lower()
        found = [
            {"id": a.id, "org_id": a.org_id, "title": a.title}
            for a in activities.values()
            if not needle or needle in a.title.lower()
        ][:limit]
        return {"activities": found}

    @app.post("/ai-tools/v1/users/names")
    async def resolve_names(body: _NamesBody) -> dict[str, dict[str, str]]:
        return {"names": {s: names.get(s, s[:8]) for s in body.subs}}

    @app.post(
        "/ai-tools/v1/groups/{group_id}/notify-leaders",
        status_code=status.HTTP_204_NO_CONTENT,
    )
    async def notify_leaders(group_id: str, body: _NotifyBody) -> Response:
        if not any(n["idempotency_key"] == body.idempotency_key for n in notifications):
            notifications.append({"group_id": group_id, **body.model_dump(mode="json")})
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return app
