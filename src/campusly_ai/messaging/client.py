"""Async HTTPX client for the frozen Messaging Schema v6 (F8) HTTP API."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal
from uuid import UUID

import httpx

from campusly_ai.messaging.models import (
    AckItem,
    AckResponse,
    ChatMessage,
    ExtendResponse,
    HistoryResponse,
    LeaseResponse,
    NackResponse,
    Principal,
    QuarantinePage,
    Subscription,
    SubscriptionList,
    validate_client_key,
    validate_metadata,
    validate_text,
)


class MessagingError(Exception):
    """Base error for Messaging API failures."""

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class MessagingUnauthorized(MessagingError):
    """401 invalid_credential."""


class MessagingScopeDenied(MessagingError):
    """403 scope_denied or forbidden."""


class MessagingUnavailable(MessagingError):
    """404 unavailable (missing, cross-principal, non-member, or deleted)."""


class MessagingConflict(MessagingError):
    """409 conflict (key_conflict, reply_target_not_found, mention_not_member, etc.)."""


class MessagingLeaseLost(MessagingConflict):
    """409 lease_lost — lease was reclaimed or no longer held."""


class MessagingNotQuarantined(MessagingConflict):
    """409 not_quarantined — delivery is not in quarantined state."""


class MessagingCursorExpired(MessagingError):
    """410 cursor_expired — scan_seq < trim_seq; caller must drain, resync, and reset."""


class MessagingRetryable(MessagingError):
    """Transient 429, 5xx, timeout, or transport failure."""


class MessagingProtocolError(MessagingError):
    """Unexpected 400/3xx or response schema mismatch."""


def _parse_error_code(resp: httpx.Response) -> str | None:
    try:
        data = resp.json()
    except Exception:
        return None
    if isinstance(data, dict) and isinstance(data.get("error"), str):
        return data["error"]
    return None


def _raise_for_status(resp: httpx.Response) -> None:
    status = resp.status_code
    if 200 <= status < 300:
        return
    code = _parse_error_code(resp)
    msg = f"messaging http {status}: {code or 'unknown'}"
    if status == 401:
        raise MessagingUnauthorized(msg, code=code, status_code=status)
    if status == 403:
        raise MessagingScopeDenied(msg, code=code, status_code=status)
    if status == 404:
        raise MessagingUnavailable(msg, code=code, status_code=status)
    if status == 409:
        if code == "lease_lost":
            raise MessagingLeaseLost(msg, code=code, status_code=status)
        if code == "not_quarantined":
            raise MessagingNotQuarantined(msg, code=code, status_code=status)
        raise MessagingConflict(msg, code=code, status_code=status)
    if status == 410 and code == "cursor_expired":
        raise MessagingCursorExpired(msg, code=code, status_code=status)
    if status == 429 or status >= 500:
        raise MessagingRetryable(msg, code=code, status_code=status)
    raise MessagingProtocolError(msg, code=code, status_code=status)


class MessagingClient:
    """Async HTTP client for Messaging Schema v6 room and F8 durable subscription APIs."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        base_url: str,
        token: Callable[[], Awaitable[str]],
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
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        bearer = await self._token()
        headers = {
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json",
        }
        url = f"{self._base_url}{path}"
        try:
            if json_body is None:
                # Strict empty body and zero Content-Type header for GET and empty-body POSTs.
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
            raise MessagingRetryable(f"messaging transport error: {type(exc).__name__}") from exc

        _raise_for_status(resp)
        return resp

    # ------------------------------------------------------------------
    # Room message operations
    # ------------------------------------------------------------------

    async def history(
        self,
        conversation_id: UUID,
        *,
        after: int | None = None,
        before: int | None = None,
        limit: int = 100,
    ) -> HistoryResponse:
        """GET /v1/conversations/{id}/messages."""
        if after is not None and before is not None:
            raise ValueError("after and before are mutually exclusive")
        if after is not None and after < 0:
            raise ValueError("after must be >= 0")
        if before is not None and before < 1:
            raise ValueError("before must be >= 1")
        if limit < 1 or limit > 100:
            raise ValueError("limit must be in 1..100")

        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before

        resp = await self._request(
            "GET",
            f"/v1/conversations/{conversation_id}/messages",
            params=params,
        )
        return HistoryResponse.model_validate(resp.json())

    async def send(
        self,
        conversation_id: UUID,
        *,
        client_key: str,
        text: str,
        reply_to_seq: int | None = None,
        mentions: Sequence[Principal] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ChatMessage:
        """POST /v1/conversations/{id}/messages."""
        validate_client_key(client_key)
        validate_text(text)
        if reply_to_seq is not None and reply_to_seq < 1:
            raise ValueError("reply_to_seq must be >= 1")
        if metadata is not None:
            validate_metadata(metadata)

        body: dict[str, Any] = {
            "client_key": client_key,
            "text": text,
        }
        if reply_to_seq is not None:
            body["reply_to_seq"] = reply_to_seq
        if mentions is not None:
            if len(mentions) > 32:
                raise ValueError("mentions cannot exceed 32 principals")
            seen: set[tuple[str, str]] = set()
            serialized_mentions: list[dict[str, str]] = []
            for m in mentions:
                pair = (m.kind, m.sub)
                if pair in seen:
                    raise ValueError("duplicate principal in mentions")
                seen.add(pair)
                serialized_mentions.append({"kind": m.kind, "sub": m.sub})
            body["mentions"] = serialized_mentions
        if metadata is not None:
            body["metadata"] = metadata

        resp = await self._request(
            "POST",
            f"/v1/conversations/{conversation_id}/messages",
            json_body=body,
        )
        return ChatMessage.model_validate(resp.json())

    # ------------------------------------------------------------------
    # F8 durable consumer operations (all 11 /v1/subscriptions* routes)
    # ------------------------------------------------------------------

    async def create_subscription(
        self,
        *,
        name: str | None = None,
        scope_kind: Literal["member"] | None = None,
        event_types: Sequence[str] | None = None,
        start_mode: Literal["head", "join_floor"] | None = None,
        max_attempts: int | None = None,
        default_visibility_ms: int | None = None,
    ) -> tuple[Subscription, bool]:
        """POST /v1/subscriptions -> `(Subscription, created)`.

        Never sends a `principal` field (derived strictly from verified JWT).
        """
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if scope_kind is not None:
            body["scope_kind"] = scope_kind
        if event_types is not None:
            if not (1 <= len(event_types) <= 5):
                raise ValueError("event_types must contain 1..5 items")
            body["event_types"] = list(event_types)
        if start_mode is not None:
            body["start_mode"] = start_mode
        if max_attempts is not None:
            if not (1 <= max_attempts <= 20):
                raise ValueError("max_attempts must be in 1..20")
            body["max_attempts"] = max_attempts
        if default_visibility_ms is not None:
            if not (1000 <= default_visibility_ms <= 300000):
                raise ValueError("default_visibility_ms must be in 1000..300000")
            body["default_visibility_ms"] = default_visibility_ms

        resp = await self._request("POST", "/v1/subscriptions", json_body=body)
        return Subscription.model_validate(resp.json()), resp.status_code == 201

    async def list_subscriptions(self) -> list[Subscription]:
        """GET /v1/subscriptions (no query params)."""
        resp = await self._request("GET", "/v1/subscriptions")
        return SubscriptionList.model_validate(resp.json()).subscriptions

    async def get_subscription(self, sub_id: UUID) -> Subscription:
        """GET /v1/subscriptions/{sub_id}."""
        resp = await self._request("GET", f"/v1/subscriptions/{sub_id}")
        return Subscription.model_validate(resp.json())

    async def delete_subscription(self, sub_id: UUID) -> None:
        """POST /v1/subscriptions/{sub_id}/delete (empty body -> 204)."""
        await self._request("POST", f"/v1/subscriptions/{sub_id}/delete")

    async def lease(
        self,
        sub_id: UUID,
        *,
        limit: int | None = None,
        visibility_ms: int | None = None,
    ) -> LeaseResponse:
        """POST /v1/subscriptions/{sub_id}/lease.

        Never auto-retries on uncertain transport errors.
        """
        body: dict[str, Any] = {}
        if limit is not None:
            if not (1 <= limit <= 50):
                raise ValueError("limit must be in 1..50")
            body["limit"] = limit
        if visibility_ms is not None:
            if not (1000 <= visibility_ms <= 300000):
                raise ValueError("visibility_ms must be in 1000..300000")
            body["visibility_ms"] = visibility_ms

        resp = await self._request("POST", f"/v1/subscriptions/{sub_id}/lease", json_body=body)
        return LeaseResponse.model_validate(resp.json())

    async def ack(self, sub_id: UUID, items: Sequence[AckItem]) -> AckResponse:
        """POST /v1/subscriptions/{sub_id}/ack (1..100 unique event_ids)."""
        if not (1 <= len(items) <= 100):
            raise ValueError("ack items must contain 1..100 entries")
        seen_ids: set[UUID] = set()
        payload_items: list[dict[str, str]] = []
        for item in items:
            if item.event_id in seen_ids:
                raise ValueError("duplicate event_id in ack items")
            seen_ids.add(item.event_id)
            payload_items.append(
                {
                    "event_id": str(item.event_id),
                    "lease_token": str(item.lease_token),
                }
            )
        resp = await self._request(
            "POST",
            f"/v1/subscriptions/{sub_id}/ack",
            json_body={"items": payload_items},
        )
        return AckResponse.model_validate(resp.json())

    async def nack(
        self,
        sub_id: UUID,
        *,
        event_id: UUID,
        lease_token: UUID,
        action: Literal["retry", "quarantine"] = "retry",
        retry_after_ms: int | None = None,
        error_code: str | None = None,
    ) -> NackResponse:
        """POST /v1/subscriptions/{sub_id}/nack."""
        body: dict[str, Any] = {
            "event_id": str(event_id),
            "lease_token": str(lease_token),
            "action": action,
        }
        if retry_after_ms is not None:
            if not (0 <= retry_after_ms <= 300000):
                raise ValueError("retry_after_ms must be in 0..300000")
            body["retry_after_ms"] = retry_after_ms
        if error_code is not None:
            body["error_code"] = error_code

        resp = await self._request("POST", f"/v1/subscriptions/{sub_id}/nack", json_body=body)
        return NackResponse.model_validate(resp.json())

    async def extend(
        self,
        sub_id: UUID,
        *,
        event_id: UUID,
        lease_token: UUID,
        visibility_ms: int | None = None,
    ) -> ExtendResponse:
        """POST /v1/subscriptions/{sub_id}/extend."""
        body: dict[str, Any] = {
            "event_id": str(event_id),
            "lease_token": str(lease_token),
        }
        if visibility_ms is not None:
            if not (1000 <= visibility_ms <= 300000):
                raise ValueError("visibility_ms must be in 1000..300000")
            body["visibility_ms"] = visibility_ms

        resp = await self._request("POST", f"/v1/subscriptions/{sub_id}/extend", json_body=body)
        return ExtendResponse.model_validate(resp.json())

    async def list_quarantine(
        self,
        sub_id: UUID,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> QuarantinePage:
        """GET /v1/subscriptions/{sub_id}/quarantine."""
        if not (1 <= limit <= 100):
            raise ValueError("limit must be in 1..100")
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        resp = await self._request(
            "GET",
            f"/v1/subscriptions/{sub_id}/quarantine",
            params=params,
        )
        return QuarantinePage.model_validate(resp.json())

    async def requeue(self, sub_id: UUID, event_id: UUID) -> None:
        """POST /v1/subscriptions/{sub_id}/quarantine/{event_id}/requeue (empty body -> 204)."""
        await self._request("POST", f"/v1/subscriptions/{sub_id}/quarantine/{event_id}/requeue")

    async def reset_subscription(
        self,
        sub_id: UUID,
        *,
        start_mode: Literal["head", "join_floor"],
    ) -> Subscription:
        """POST /v1/subscriptions/{sub_id}/reset."""
        resp = await self._request(
            "POST",
            f"/v1/subscriptions/{sub_id}/reset",
            json_body={"start_mode": start_mode},
        )
        return Subscription.model_validate(resp.json())
