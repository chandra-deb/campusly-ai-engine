"""Async HTTP client for AI -> Core tool endpoints."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from campusly_ai.core.models import (
    ActivityRef,
    AgentCredential,
    GroupContext,
    PublicActivity,
)


class CoreUnavailable(Exception):
    """Transient Core 5xx, 429, timeout, or transport failure."""


class CoreContractError(Exception):
    """Core returned an unexpected 4xx or violated the strict response allowlist."""


class _SearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    activities: list[ActivityRef]


class _NamesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: dict[str, str]


class CoreClient:
    """Async client calling Core's /ai-tools/v1/* endpoints with narrow per-call scopes."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        token: Callable[[frozenset[str]], str],
        *,
        timeout: float = 10.0,
    ) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout

    async def _request(
        self,
        method: str,
        path: str,
        *,
        scope: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        bearer = self._token(frozenset({scope}))
        headers = {
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json",
        }
        url = f"{self._base_url}{path}"
        try:
            if json_body is None:
                resp = await self._http.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    timeout=self._timeout,
                    follow_redirects=False,
                )
            else:
                resp = await self._http.request(
                    method,
                    url,
                    params=params,
                    headers=headers,
                    json=json_body,
                    timeout=self._timeout,
                    follow_redirects=False,
                )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise CoreUnavailable(f"core transport error: {type(exc).__name__}") from exc

        if allow_404 and resp.status_code == 404:
            return None
        if resp.status_code == 429 or resp.status_code >= 500:
            raise CoreUnavailable(f"core http {resp.status_code}")
        if not (200 <= resp.status_code < 300):
            raise CoreContractError(f"unexpected core http {resp.status_code}")
        return resp

    def _parse_json(self, resp: httpx.Response) -> Any:
        try:
            return resp.json()
        except Exception as exc:
            raise CoreContractError("invalid JSON from Core") from exc

    async def group_context(self, group_id: str) -> GroupContext | None:
        """GET /ai-tools/v1/groups/{id} (scope groups:read)."""
        resp = await self._request(
            "GET",
            f"/ai-tools/v1/groups/{group_id}",
            scope="groups:read",
            allow_404=True,
        )
        if resp is None:
            return None
        try:
            return GroupContext.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid GroupContext payload") from exc

    async def agent_credential(self, agent_sub: str) -> AgentCredential:
        """POST /ai-tools/v1/agents/{agent_sub}/credential (scope agents:credential)."""
        resp = await self._request(
            "POST",
            f"/ai-tools/v1/agents/{agent_sub}/credential",
            scope="agents:credential",
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return AgentCredential.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid AgentCredential payload") from exc

    async def public_activity(self, activity_id: int) -> PublicActivity | None:
        """GET /ai-tools/v1/activities/{id}/public (scope activities:read); 404 -> None."""
        resp = await self._request(
            "GET",
            f"/ai-tools/v1/activities/{activity_id}/public",
            scope="activities:read",
            allow_404=True,
        )
        if resp is None:
            return None
        try:
            return PublicActivity.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid PublicActivity payload") from exc

    async def search_activities(self, query: str, limit: int = 5) -> list[ActivityRef]:
        """GET /ai-tools/v1/activities/search?q=&limit= (scope activities:read)."""
        resp = await self._request(
            "GET",
            "/ai-tools/v1/activities/search",
            scope="activities:read",
            params={"q": query, "limit": limit},
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return _SearchResponse.model_validate(self._parse_json(resp)).activities
        except ValidationError as exc:
            raise CoreContractError("invalid search_activities payload") from exc

    async def user_names(self, subs: Sequence[str]) -> dict[str, str]:
        """POST /ai-tools/v1/users/names (scope users:names)."""
        unique_subs = list(dict.fromkeys(subs))
        if not unique_subs:
            return {}
        resp = await self._request(
            "POST",
            "/ai-tools/v1/users/names",
            scope="users:names",
            json_body={"subs": unique_subs},
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return _NamesResponse.model_validate(self._parse_json(resp)).names
        except ValidationError as exc:
            raise CoreContractError("invalid user_names payload") from exc

    async def notify_leaders(
        self,
        group_id: str,
        *,
        kind: Literal["escalation", "conflict"],
        message_id: UUID,
        summary: str,
        idempotency_key: str,
    ) -> None:
        """POST /ai-tools/v1/groups/{id}/notify-leaders (scope leaders:notify)."""
        await self._request(
            "POST",
            f"/ai-tools/v1/groups/{group_id}/notify-leaders",
            scope="leaders:notify",
            json_body={
                "kind": kind,
                "message_id": str(message_id),
                "summary": summary,
                "idempotency_key": idempotency_key,
            },
        )
