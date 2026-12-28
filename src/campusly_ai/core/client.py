"""Async HTTP client for AI -> Core V1 & V2 read-only / dry-run tool endpoints."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date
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
from campusly_ai.core.v2_models import (
    ActivityAttendanceReport,
    OrgActivitiesList,
    OrganizerActivityDetail,
    OrganizerContext,
    OrgAttendanceReport,
    OrgGroupsListOut,
    OrgMemberListOut,
    OrgPowerAuditOut,
    PowerCatalogOut,
    ProposalValidationErrorItem,
    ScheduledActionDetailOut,
    ScheduledActionsListOut,
    StudentSearchResult,
    V2Action,
    ValidateProposalResult,
    canonicalize_v2_actions,
)


class CoreUnavailable(Exception):
    """Transient Core 5xx, 429, timeout, or transport failure."""


class CorePermissionDenied(Exception):
    """Core returned 403 permission_denied (e.g. organizer role revoked)."""


class CoreContractError(Exception):
    """Core returned an unexpected 4xx or violated the strict response allowlist."""


class _SearchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    activities: list[ActivityRef]


class _NamesResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: dict[str, str]


def _extract_error_code(resp: httpx.Response) -> str | None:
    try:
        data = resp.json()
    except Exception:
        return None
    if isinstance(data, dict) and isinstance(data.get("error"), str):
        return data["error"]
    return None


class CoreClient:
    """Async client calling Core's /ai-tools/v1/* and /ai-tools/v2/* endpoints."""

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
        actor_id: str | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
        allow_422: bool = False,
    ) -> httpx.Response | None:
        bearer = self._token(frozenset({scope}))
        headers = {
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json",
        }
        if actor_id is not None:
            cleaned_actor = actor_id.strip()
            if not cleaned_actor:
                raise ValueError("actor_id must be non-blank when supplied")
            headers["X-Campusly-Actor-Id"] = cleaned_actor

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
        if allow_422 and resp.status_code == 422:
            return resp
        if resp.status_code == 403 and _extract_error_code(resp) == "permission_denied":
            raise CorePermissionDenied("core denied organizer permission")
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

    # ------------------------------------------------------------------
    # V1 endpoints (`/ai-tools/v1/*`)
    # ------------------------------------------------------------------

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
        """POST /ai-tools/v1/agents/{agent_sub}/credential (scope agents:credential).

        Supports both `org-<id>-assistant` and `pa-<user_id>`. Raises `CorePermissionDenied`
        when Core returns `403 permission_denied` for a revoked personal assistant owner.
        """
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

    # ------------------------------------------------------------------
    # V2 Read-Only & Dry-Run Validation Endpoints (`/ai-tools/v2/*`)
    # ------------------------------------------------------------------

    async def user_context(
        self,
        user_id: str,
        *,
        actor_id: str | None = None,
    ) -> OrganizerContext | None:
        """GET /ai-tools/v2/users/{user_id}/context (scope users:context)."""
        cleaned_user_id = user_id.strip()
        if not cleaned_user_id:
            raise ValueError("user_id must be non-blank")
        effective_actor = cleaned_user_id if actor_id is None else actor_id.strip()
        if effective_actor != cleaned_user_id:
            raise ValueError("actor_id must match user_id for user_context")
        resp = await self._request(
            "GET",
            f"/ai-tools/v2/users/{cleaned_user_id}/context",
            scope="users:context",
            actor_id=effective_actor,
            allow_404=True,
        )
        if resp is None:
            return None
        try:
            return OrganizerContext.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid OrganizerContext payload") from exc

    async def list_org_activities(
        self,
        org_id: int,
        *,
        actor_id: str,
        q: str | None = None,
        statuses: Sequence[str] | None = None,
        session_date: date | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        upcoming_only: bool = False,
        limit: int = 20,
    ) -> OrgActivitiesList:
        """GET /ai-tools/v2/orgs/{org_id}/activities (scope activities:manage_read)."""
        params: dict[str, Any] = {"limit": max(1, min(limit, 50))}
        if q is not None and q.strip():
            params["q"] = q.strip()[:128]
        if statuses:
            params["statuses"] = ",".join(s.strip().upper() for s in statuses if s.strip())
        if session_date is not None:
            params["session_date"] = session_date.isoformat()
        if from_date is not None:
            params["from_date"] = from_date.isoformat()
        if to_date is not None:
            params["to_date"] = to_date.isoformat()
        if upcoming_only:
            params["upcoming_only"] = "true"

        resp = await self._request(
            "GET",
            f"/ai-tools/v2/orgs/{org_id}/activities",
            scope="activities:manage_read",
            actor_id=actor_id,
            params=params,
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return OrgActivitiesList.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid OrgActivitiesList payload") from exc

    async def organizer_activity(
        self,
        activity_id: int,
        *,
        actor_id: str,
    ) -> OrganizerActivityDetail | None:
        """GET /ai-tools/v2/activities/{activity_id} (scope activities:manage_read)."""
        resp = await self._request(
            "GET",
            f"/ai-tools/v2/activities/{activity_id}",
            scope="activities:manage_read",
            actor_id=actor_id,
            allow_404=True,
        )
        if resp is None:
            return None
        try:
            return OrganizerActivityDetail.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid OrganizerActivityDetail payload") from exc

    async def activity_attendance_report(
        self,
        activity_id: int,
        *,
        actor_id: str,
        session_id: int | None = None,
        session_date: date | None = None,
        include_unscanned_window_id: int | None = None,
    ) -> ActivityAttendanceReport | None:
        """GET /ai-tools/v2/activities/{activity_id}/attendance-report (scope attendance:read)."""
        params: dict[str, Any] = {}
        if session_id is not None:
            params["session_id"] = session_id
        if session_date is not None:
            params["session_date"] = session_date.isoformat()
        if include_unscanned_window_id is not None:
            params["include_unscanned_window_id"] = include_unscanned_window_id

        resp = await self._request(
            "GET",
            f"/ai-tools/v2/activities/{activity_id}/attendance-report",
            scope="attendance:read",
            actor_id=actor_id,
            params=params or None,
            allow_404=True,
        )
        if resp is None:
            return None
        try:
            return ActivityAttendanceReport.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid ActivityAttendanceReport payload") from exc

    async def org_attendance_report(
        self,
        org_id: int,
        *,
        actor_id: str,
        session_date: date | None = None,
        activity_ids: Sequence[int] | None = None,
    ) -> OrgAttendanceReport:
        """GET /ai-tools/v2/orgs/{org_id}/attendance-report (scope attendance:read)."""
        params: dict[str, Any] = {}
        if session_date is not None:
            params["session_date"] = session_date.isoformat()
        if activity_ids:
            unique_ids = list(dict.fromkeys(int(a) for a in activity_ids if int(a) >= 1))[:10]
            if unique_ids:
                params["activity_ids"] = ",".join(str(a) for a in unique_ids)
        if not params:
            raise ValueError("at least one of session_date or activity_ids is required")

        resp = await self._request(
            "GET",
            f"/ai-tools/v2/orgs/{org_id}/attendance-report",
            scope="attendance:read",
            actor_id=actor_id,
            params=params,
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return OrgAttendanceReport.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid OrgAttendanceReport payload") from exc

    async def search_students(
        self,
        query: str,
        *,
        actor_id: str,
        limit: int = 10,
    ) -> StudentSearchResult:
        """GET /ai-tools/v2/students/search (scope students:search)."""
        cleaned = query.strip()
        if len(cleaned) < 2:
            raise ValueError("student search query must be at least 2 characters")
        resp = await self._request(
            "GET",
            "/ai-tools/v2/students/search",
            scope="students:search",
            actor_id=actor_id,
            params={"q": cleaned[:100], "limit": max(1, min(limit, 20))},
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return StudentSearchResult.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid StudentSearchResult payload") from exc

    async def validate_proposal(
        self,
        org_id: int,
        actions: Sequence[V2Action | dict[str, Any]],
        *,
        actor_id: str,
    ) -> ValidateProposalResult:
        """POST /ai-tools/v2/proposals/validate (scope proposals:validate, read-only dry-run)."""
        _, canonical_actions = canonicalize_v2_actions(actions)
        resp = await self._request(
            "POST",
            "/ai-tools/v2/proposals/validate",
            scope="proposals:validate",
            actor_id=actor_id,
            json_body={
                "org_id": org_id,
                "actions": canonical_actions,
            },
            allow_422=True,
        )
        if resp is None:
            raise CoreContractError("missing response body")
        if resp.status_code == 422:
            msg = "Proposal payload rejected by Core schema validation."
            try:
                err_body = resp.json()
            except ValueError:
                err_body = None
            if isinstance(err_body, dict):
                detail = err_body.get("detail")
                if isinstance(detail, list) and detail:
                    first = detail[0]
                    if isinstance(first, dict) and isinstance(first.get("msg"), str):
                        msg = first["msg"][:500]
                elif isinstance(err_body.get("message"), str):
                    msg = err_body["message"][:500]
            return ValidateProposalResult(
                valid=False,
                errors=[
                    ProposalValidationErrorItem(
                        action_index=0,
                        code="validation_failed",
                        message=msg,
                    )
                ],
            )
        try:
            return ValidateProposalResult.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid ValidateProposalResult payload") from exc

    async def list_org_groups(
        self,
        org_id: int,
        *,
        actor_id: str,
        limit: int = 25,
    ) -> OrgGroupsListOut:
        """GET /ai-tools/v2/orgs/{org_id}/groups (scope groups:manage_read)."""
        resp = await self._request(
            "GET",
            f"/ai-tools/v2/orgs/{org_id}/groups",
            scope="groups:manage_read",
            actor_id=actor_id,
            params={"limit": max(1, min(limit, 50))},
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return OrgGroupsListOut.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid OrgGroupsListOut payload") from exc

    async def list_org_members(
        self,
        org_id: int,
        *,
        actor_id: str,
    ) -> OrgMemberListOut:
        """GET /ai-tools/v2/orgs/{org_id}/members (scope org_members:read)."""
        resp = await self._request(
            "GET",
            f"/ai-tools/v2/orgs/{org_id}/members",
            scope="org_members:read",
            actor_id=actor_id,
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return OrgMemberListOut.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid OrgMemberListOut payload") from exc

    async def get_org_power_audit(
        self,
        org_id: int,
        *,
        actor_id: str,
        student_id: int | None = None,
        limit: int = 20,
    ) -> OrgPowerAuditOut:
        """GET /ai-tools/v2/orgs/{org_id}/power-audit (scope org_members:read)."""
        params: dict[str, Any] = {"limit": max(1, min(limit, 50))}
        if student_id is not None:
            params["student_id"] = student_id
        resp = await self._request(
            "GET",
            f"/ai-tools/v2/orgs/{org_id}/power-audit",
            scope="org_members:read",
            actor_id=actor_id,
            params=params,
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return OrgPowerAuditOut.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid OrgPowerAuditOut payload") from exc

    async def get_power_catalog(
        self,
        *,
        actor_id: str,
    ) -> PowerCatalogOut:
        """GET /ai-tools/v2/power-catalog (scope org_members:read)."""
        resp = await self._request(
            "GET",
            "/ai-tools/v2/power-catalog",
            scope="org_members:read",
            actor_id=actor_id,
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return PowerCatalogOut.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid PowerCatalogOut payload") from exc

    async def list_scheduled_actions(
        self,
        org_id: int,
        *,
        actor_id: str,
        status: str | None = None,
        activity_id: int | None = None,
        limit: int = 50,
    ) -> ScheduledActionsListOut:
        """GET /ai-tools/v2/orgs/{org_id}/scheduled-actions (scope schedules:read)."""
        params: dict[str, Any] = {"limit": max(1, min(limit, 50))}
        if status is not None and status.strip():
            params["status"] = status.strip().lower()
        if activity_id is not None:
            if isinstance(activity_id, bool) or activity_id < 1:
                raise ValueError("activity_id must be >= 1")
            params["activity_id"] = activity_id
        resp = await self._request(
            "GET",
            f"/ai-tools/v2/orgs/{org_id}/scheduled-actions",
            scope="schedules:read",
            actor_id=actor_id,
            params=params,
        )
        if resp is None:
            raise CoreContractError("missing response body")
        try:
            return ScheduledActionsListOut.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid ScheduledActionsListOut payload") from exc

    async def get_scheduled_action(
        self,
        org_id: int,
        scheduled_action_id: str,
        *,
        actor_id: str,
    ) -> ScheduledActionDetailOut | None:
        """GET /ai-tools/v2/orgs/{org_id}/scheduled-actions/{id} (scope schedules:read)."""
        try:
            cleaned_id = str(UUID(scheduled_action_id.strip()))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("scheduled_action_id must be a valid UUID string") from exc
        resp = await self._request(
            "GET",
            f"/ai-tools/v2/orgs/{org_id}/scheduled-actions/{cleaned_id}",
            scope="schedules:read",
            actor_id=actor_id,
            allow_404=True,
        )
        if resp is None:
            return None
        try:
            return ScheduledActionDetailOut.model_validate(self._parse_json(resp))
        except ValidationError as exc:
            raise CoreContractError("invalid ScheduledActionDetailOut payload") from exc
