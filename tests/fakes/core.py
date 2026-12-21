"""In-memory Core AI-tools fake verifying AI -> Core Ed25519 JWTs and scopes."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from campusly_ai.auth.ai_tokens import AI_TO_CORE_AUDIENCE
from campusly_ai.core.models import GroupContext, PublicActivity


@dataclass
class _StoredActivity:
    activity: PublicActivity
    published: bool = True
    extra_fields: dict[str, Any] = field(default_factory=dict)


class FakeCore:
    """In-memory Core AI-tools service exposed via httpx.MockTransport."""

    def __init__(
        self,
        *,
        ai_public_key: Ed25519PublicKey | None = None,
        ai_issuer: str = "campusly-ai",
        now: datetime | None = None,
    ) -> None:
        self._ai_public_key = ai_public_key
        self._ai_issuer = ai_issuer
        self._now = now or datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
        self.groups: dict[str, GroupContext] = {}
        self._activities: dict[int, _StoredActivity] = {}
        self.names: dict[str, str] = {}
        self.notifications: list[dict[str, Any]] = []
        self.recorded_scopes: list[tuple[str, frozenset[str]]] = []
        self._fail_queue: list[int] = []
        self._agent_token_counter = 0
        self.transport = httpx.MockTransport(self._handle)

    @property
    def now(self) -> datetime:
        return self._now

    def advance_time(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now

    def fail_next(self, status_code: int) -> None:
        self._fail_queue.append(status_code)

    def add_group(self, ctx: GroupContext) -> None:
        self.groups[ctx.group_id] = ctx
        for leader in ctx.leaders:
            self.names.setdefault(leader.sub, leader.name)

    def add_activity(
        self,
        activity: PublicActivity,
        *,
        published: bool = True,
        extra_fields: dict[str, Any] | None = None,
    ) -> None:
        self._activities[activity.id] = _StoredActivity(
            activity=activity,
            published=published,
            extra_fields=dict(extra_fields or {}),
        )

    def _verify_auth(self, request: httpx.Request, required_scope: str) -> httpx.Response | None:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return httpx.Response(401, json={"error": "unauthorized"})
        token = auth[7:].strip()

        if self._ai_public_key is not None:
            try:
                claims = jwt.decode(
                    token,
                    key=self._ai_public_key,
                    algorithms=["EdDSA"],
                    audience=AI_TO_CORE_AUDIENCE,
                    issuer=self._ai_issuer,
                    options={"verify_exp": False, "verify_iat": False},
                )
            except jwt.PyJWTError:
                return httpx.Response(401, json={"error": "unauthorized"})
            scopes = frozenset(str(claims.get("scope", "")).split())
        else:
            # Simple non-JWT bearer format for lightweight tests: "scope1 scope2"
            scopes = frozenset(token.split())

        self.recorded_scopes.append((request.url.path, scopes))
        if required_scope not in scopes:
            return httpx.Response(403, json={"error": "forbidden"})
        return None

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self._fail_queue:
            return httpx.Response(self._fail_queue.pop(0), json={"error": "unavailable"})

        path = request.url.path

        # GET /ai-tools/v1/groups/{id}
        m = re.fullmatch(r"/ai-tools/v1/groups/([^/]+)", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "groups:read")
            if err is not None:
                return err
            grp = self.groups.get(m.group(1))
            if grp is None:
                return httpx.Response(404, json={"error": "not_found"})
            return httpx.Response(200, json=grp.model_dump(mode="json"))

        # POST /ai-tools/v1/agents/{agent_sub}/credential
        m = re.fullmatch(r"/ai-tools/v1/agents/([^/]+)/credential", path)
        if m and request.method == "POST":
            err = self._verify_auth(request, "agents:credential")
            if err is not None:
                return err
            agent_sub = m.group(1)
            self._agent_token_counter += 1
            expires = self._now + timedelta(seconds=300)
            return httpx.Response(
                200,
                json={
                    "token": f"agent:{agent_sub}",
                    "expires_at": expires.isoformat(),
                },
            )

        # GET /ai-tools/v1/activities/{id}/public
        m = re.fullmatch(r"/ai-tools/v1/activities/(\d+)/public", path)
        if m and request.method == "GET":
            err = self._verify_auth(request, "activities:read")
            if err is not None:
                return err
            stored = self._activities.get(int(m.group(1)))
            if stored is None or not stored.published:
                return httpx.Response(404, json={"error": "not_found"})
            payload = stored.activity.model_dump(mode="json")
            payload.update(stored.extra_fields)
            return httpx.Response(200, json=payload)

        # GET /ai-tools/v1/activities/search
        if path == "/ai-tools/v1/activities/search" and request.method == "GET":
            err = self._verify_auth(request, "activities:read")
            if err is not None:
                return err
            qs = parse_qs(request.url.query.decode("utf-8"))
            q = (qs.get("q", [""])[0]).strip().lower()
            limit = int(qs.get("limit", ["5"])[0])
            matches = [
                {
                    "id": s.activity.id,
                    "org_id": s.activity.org_id,
                    "title": s.activity.title,
                }
                for s in self._activities.values()
                if s.published and (not q or q in s.activity.title.lower())
            ][:limit]
            return httpx.Response(200, json={"activities": matches})

        # POST /ai-tools/v1/users/names
        if path == "/ai-tools/v1/users/names" and request.method == "POST":
            err = self._verify_auth(request, "users:names")
            if err is not None:
                return err
            body = json.loads(request.content.decode("utf-8"))
            subs = body.get("subs", [])
            resolved = {s: self.names[s] for s in subs if s in self.names}
            return httpx.Response(200, json={"names": resolved})

        # POST /ai-tools/v1/groups/{id}/notify-leaders
        m = re.fullmatch(r"/ai-tools/v1/groups/([^/]+)/notify-leaders", path)
        if m and request.method == "POST":
            err = self._verify_auth(request, "leaders:notify")
            if err is not None:
                return err
            body = json.loads(request.content.decode("utf-8"))
            idem = body.get("idempotency_key")
            if not any(n.get("idempotency_key") == idem for n in self.notifications):
                self.notifications.append({"group_id": m.group(1), **body})
            return httpx.Response(204)

        return httpx.Response(404, json={"error": "not_found"})
