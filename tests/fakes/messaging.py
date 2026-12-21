"""In-memory Schema v6 (F8) Messaging Engine fake exposed via httpx.MockTransport."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx

from campusly_ai.messaging.models import (
    ALL_EVENT_TYPES,
    EVENT_CONVERSATION_DELETED,
    EVENT_MEMBER_ADDED,
    EVENT_MEMBER_REMOVED,
    EVENT_MESSAGE_CREATED,
    EVENT_MESSAGE_REDACTED,
    ChatMessage,
    validate_client_key,
    validate_metadata,
    validate_text,
)

DEFAULT_SCOPES = frozenset({"events:consume", "history", "send", "members:read"})


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class _StoredMessage:
    id: UUID
    seq: int
    sender: str
    created_at: datetime
    text: str | None
    reply_to_seq: int | None = None
    mentions: list[str] = field(default_factory=list)
    metadata: dict[str, Any] | None = None
    redacted_at: datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        base: dict[str, Any] = {
            "id": str(self.id),
            "seq": self.seq,
            "sender": self.sender,
            "created_at": _rfc3339(self.created_at),
        }
        if self.redacted_at is not None:
            base["redacted_at"] = _rfc3339(self.redacted_at)
            return base
        assert self.text is not None
        base["text"] = self.text
        if self.reply_to_seq is not None:
            base["reply_to_seq"] = self.reply_to_seq
        if self.mentions:
            base["mentions"] = list(self.mentions)
        if self.metadata is not None:
            base["metadata"] = self.metadata
        return base


@dataclass
class _Room:
    id: UUID
    kind: str = "group"
    members: dict[str, int] = field(default_factory=dict)  # principal -> joined_seq
    messages: list[_StoredMessage] = field(default_factory=list)
    send_keys: dict[tuple[str, str], tuple[str, _StoredMessage]] = field(default_factory=dict)
    deleted: bool = False

    @property
    def last_seq(self) -> int:
        return len(self.messages)


@dataclass
class _DurableEvent:
    event_id: UUID
    event_seq: int
    event_type: str
    conversation_id: UUID
    conversation_kind: str
    seq: int
    created_at: datetime
    message_id: UUID | None = None
    target_principals: set[str] = field(default_factory=set)


@dataclass
class _Delivery:
    event: _DurableEvent
    target_principal: str | None = None
    state: str = "pending"  # pending | leased | acked | quarantined | revoked | deleted
    attempt_count: int = 0
    requeue_count: int = 0
    requeued_from_terminal: bool = False
    lease_token: UUID | None = None
    acked_lease_token: UUID | None = None
    leased_until: datetime | None = None
    next_attempt_at: datetime | None = None
    terminal_at: datetime | None = None
    last_error_code: str | None = None


@dataclass
class _Subscription:
    id: UUID
    name: str
    principal: str
    scope_kind: str
    event_types: list[str]
    start_mode: str
    start_seq: int
    created_head_seq: int
    scan_seq: int
    ack_seq: int
    max_attempts: int
    default_visibility_ms: int
    created_at: datetime
    updated_at: datetime
    deliveries: dict[UUID, _Delivery] = field(default_factory=dict)


class FakeMessaging:
    """Protocol-accurate in-memory Schema v6 Messaging Engine for tests."""

    def __init__(self, *, now: datetime | None = None) -> None:
        self._now = now or datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
        self._rooms: dict[UUID, _Room] = {}
        self._events: list[_DurableEvent] = []
        self._last_event_seq: int = 0
        self._trim_seq: int = 0
        self._subscriptions: dict[UUID, _Subscription] = {}
        self._fail_queue: list[tuple[int, str]] = []
        self.requests: list[tuple[str, str]] = []
        self.transport = httpx.MockTransport(self._handle)

    @property
    def now(self) -> datetime:
        return self._now

    def advance_time(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now

    def fail_next(self, status_code: int, error: str = "storage_unavailable") -> None:
        self._fail_queue.append((status_code, error))

    def _emit_event(
        self,
        *,
        event_type: str,
        conversation_id: UUID,
        conversation_kind: str,
        seq: int,
        message_id: UUID | None = None,
        targets: Iterable[str] = (),
    ) -> _DurableEvent:
        self._last_event_seq += 1
        evt = _DurableEvent(
            event_id=uuid4(),
            event_seq=self._last_event_seq,
            event_type=event_type,
            conversation_id=conversation_id,
            conversation_kind=conversation_kind,
            seq=seq,
            created_at=self._now,
            message_id=message_id,
            target_principals=set(targets),
        )
        self._events.append(evt)
        return evt

    def add_group(
        self,
        conversation_id: UUID,
        members: Iterable[str],
        *,
        kind: str = "group",
        joined_seqs: dict[str, int] | None = None,
    ) -> None:
        joined = joined_seqs or {}
        room = _Room(
            id=conversation_id,
            kind=kind,
            members={m: joined.get(m, 0) for m in members},
        )
        self._rooms[conversation_id] = room

    def add_member(self, conversation_id: UUID, principal: str) -> None:
        room = self._rooms[conversation_id]
        if principal in room.members:
            return
        joined_seq = room.last_seq
        room.members[principal] = joined_seq
        self._emit_event(
            event_type=EVENT_MEMBER_ADDED,
            conversation_id=conversation_id,
            conversation_kind=room.kind,
            seq=joined_seq,
            targets=[principal],
        )

    def remove_member(self, conversation_id: UUID, principal: str) -> None:
        room = self._rooms[conversation_id]
        if principal not in room.members:
            return
        del room.members[principal]
        self._emit_event(
            event_type=EVENT_MEMBER_REMOVED,
            conversation_id=conversation_id,
            conversation_kind=room.kind,
            seq=room.last_seq,
            targets=[principal],
        )

    def delete_group(self, conversation_id: UUID) -> None:
        room = self._rooms[conversation_id]
        captured = list(room.members.keys())
        last_seq = room.last_seq
        room.deleted = True
        room.members.clear()
        self._emit_event(
            event_type=EVENT_CONVERSATION_DELETED,
            conversation_id=conversation_id,
            conversation_kind=room.kind,
            seq=last_seq,
            targets=captured,
        )

    def post(
        self,
        conversation_id: UUID,
        sender: str,
        text: str,
        *,
        reply_to_seq: int | None = None,
        mentions: Iterable[str] = (),
        metadata: dict[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> ChatMessage:
        room = self._rooms[conversation_id]
        seq = room.last_seq + 1
        ts = created_at or self._now
        stored = _StoredMessage(
            id=uuid4(),
            seq=seq,
            sender=sender,
            created_at=ts,
            text=text,
            reply_to_seq=reply_to_seq,
            mentions=sorted(set(mentions)),
            metadata=metadata,
        )
        room.messages.append(stored)
        self._emit_event(
            event_type=EVENT_MESSAGE_CREATED,
            conversation_id=conversation_id,
            conversation_kind=room.kind,
            seq=seq,
            message_id=stored.id,
        )
        return ChatMessage.model_validate(stored.to_wire())

    def redact(self, conversation_id: UUID, seq: int) -> ChatMessage:
        room = self._rooms[conversation_id]
        stored = room.messages[seq - 1]
        if stored.redacted_at is None:
            stored.redacted_at = self._now
            stored.text = None
            stored.reply_to_seq = None
            stored.mentions = []
            stored.metadata = None
            self._emit_event(
                event_type=EVENT_MESSAGE_REDACTED,
                conversation_id=conversation_id,
                conversation_kind=room.kind,
                seq=seq,
                message_id=stored.id,
            )
        return ChatMessage.model_validate(stored.to_wire())

    def inject_unknown_event(
        self,
        conversation_id: UUID,
        event_type: str,
        *,
        target_principal: str,
    ) -> UUID:
        room = self._rooms[conversation_id]
        evt = self._emit_event(
            event_type=event_type,
            conversation_id=conversation_id,
            conversation_kind=room.kind,
            seq=room.last_seq,
            targets=[target_principal],
        )
        return evt.event_id

    def trim_events(self, up_to_seq: int) -> None:
        """Advance trim_seq and delete retained events <= up_to_seq."""
        self._trim_seq = max(self._trim_seq, min(up_to_seq, self._last_event_seq))
        self._events = [e for e in self._events if e.event_seq > self._trim_seq]

    def messages(self, conversation_id: UUID) -> list[ChatMessage]:
        room = self._rooms[conversation_id]
        return [ChatMessage.model_validate(m.to_wire()) for m in room.messages]

    # ------------------------------------------------------------------
    # HTTP handler
    # ------------------------------------------------------------------

    def _error(self, status_code: int, code: str) -> httpx.Response:
        return httpx.Response(status_code, json={"error": code})

    def _parse_auth(self, request: httpx.Request) -> tuple[str, str, frozenset[str]] | None:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return None
        raw = auth[7:].strip()
        if not raw:
            return None
        if "|" in raw:
            principal, scope_str = raw.split("|", 1)
            scopes = frozenset(scope_str.split())
        else:
            principal = raw
            scopes = DEFAULT_SCOPES
        if ":" not in principal:
            return None
        kind, _ = principal.split(":", 1)
        if kind not in ("human", "agent", "service"):
            return None
        return principal, kind, scopes

    def _require_agent_consume(self, request: httpx.Request) -> tuple[str, httpx.Response | None]:
        parsed = self._parse_auth(request)
        if parsed is None:
            return "", self._error(401, "invalid_credential")
        principal, kind, scopes = parsed
        if kind != "agent" or "events:consume" not in scopes:
            return "", self._error(403, "scope_denied")
        return principal, None

    def _sub_wire(self, sub: _Subscription) -> dict[str, Any]:
        pending_count = sum(1 for d in sub.deliveries.values() if d.state == "pending")
        active_leases = sum(1 for d in sub.deliveries.values() if d.state == "leased")
        quarantined_count = sum(1 for d in sub.deliveries.values() if d.state == "quarantined")
        return {
            "id": str(sub.id),
            "name": sub.name,
            "principal": sub.principal,
            "scope_kind": sub.scope_kind,
            "event_types": list(sub.event_types),
            "start_mode": sub.start_mode,
            "start_seq": sub.start_seq,
            "created_head_seq": sub.created_head_seq,
            "scan_seq": sub.scan_seq,
            "ack_seq": sub.ack_seq,
            "trim_seq": self._trim_seq,
            "last_event_seq": self._last_event_seq,
            "cursor_expired": sub.scan_seq < self._trim_seq,
            "lag_events": max(0, self._last_event_seq - sub.ack_seq),
            "pending_count": pending_count,
            "active_leases": active_leases,
            "quarantined_count": quarantined_count,
            "max_attempts": sub.max_attempts,
            "default_visibility_ms": sub.default_visibility_ms,
            "created_at": _rfc3339(sub.created_at),
            "updated_at": _rfc3339(sub.updated_at),
        }

    def _advance_ack_seq(self, sub: _Subscription) -> None:
        in_progress = [
            d.event.event_seq
            for d in sub.deliveries.values()
            if d.state in ("pending", "leased") and not d.requeued_from_terminal
        ]
        candidate = (min(in_progress) - 1) if in_progress else sub.scan_seq
        sub.ack_seq = max(sub.ack_seq, candidate)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if self._fail_queue:
            code, err = self._fail_queue.pop(0)
            return self._error(code, err)

        # Subscription routes
        if path == "/v1/subscriptions":
            return self._handle_subscriptions_collection(request)

        m = re.fullmatch(r"/v1/subscriptions/([^/]+)", path)
        if m:
            return self._handle_subscription_get(request, m.group(1))

        m = re.fullmatch(r"/v1/subscriptions/([^/]+)/(delete|lease|ack|nack|extend|reset)", path)
        if m:
            return self._handle_subscription_action(request, m.group(1), m.group(2))

        m = re.fullmatch(r"/v1/subscriptions/([^/]+)/quarantine", path)
        if m:
            return self._handle_quarantine_list(request, m.group(1))

        m = re.fullmatch(r"/v1/subscriptions/([^/]+)/quarantine/([^/]+)/requeue", path)
        if m:
            return self._handle_quarantine_requeue(request, m.group(1), m.group(2))

        # Room message routes
        m = re.fullmatch(r"/v1/conversations/([^/]+)/messages", path)
        if m:
            return self._handle_room_messages(request, m.group(1))

        return self._error(404, "unavailable")

    def _handle_room_messages(self, request: httpx.Request, raw_conv_id: str) -> httpx.Response:
        parsed = self._parse_auth(request)
        if parsed is None:
            return self._error(401, "invalid_credential")
        principal, _, scopes = parsed

        try:
            conv_id = UUID(raw_conv_id)
        except ValueError:
            return self._error(400, "invalid_request")

        room = self._rooms.get(conv_id)
        if room is None or room.deleted or principal not in room.members:
            return self._error(404, "unavailable")

        if request.method == "GET":
            if "history" not in scopes:
                return self._error(403, "scope_denied")
            qs = parse_qs(request.url.query.decode("utf-8"))
            if "after" in qs and "before" in qs:
                return self._error(400, "invalid_request")
            limit = int(qs["limit"][0]) if "limit" in qs else 50
            if limit < 1 or limit > 100:
                return self._error(400, "invalid_request")
            if "after" in qs:
                after = int(qs["after"][0])
                msgs = [m for m in room.messages if m.seq > after][:limit]
            elif "before" in qs:
                before = int(qs["before"][0])
                msgs = [m for m in room.messages if m.seq < before][-limit:]
            else:
                msgs = room.messages[-limit:]
            return httpx.Response(
                200,
                json={"messages": [m.to_wire() for m in msgs], "last_seq": room.last_seq},
            )

        if request.method == "POST":
            if "send" not in scopes:
                return self._error(403, "scope_denied")
            try:
                body = json.loads(request.content.decode("utf-8"))
            except Exception:
                return self._error(400, "invalid_request")
            if not isinstance(body, dict):
                return self._error(400, "invalid_request")
            allowed_keys = {"client_key", "text", "reply_to_seq", "mentions", "metadata"}
            if not set(body.keys()) <= allowed_keys:
                return self._error(400, "invalid_request")
            client_key = body.get("client_key")
            text = body.get("text")
            if not isinstance(client_key, str) or not isinstance(text, str):
                return self._error(400, "invalid_request")
            try:
                validate_client_key(client_key)
                validate_text(text)
            except ValueError:
                return self._error(400, "invalid_request")

            reply_to_seq = body.get("reply_to_seq")
            if reply_to_seq is not None and (
                isinstance(reply_to_seq, bool)
                or not isinstance(reply_to_seq, int)
                or reply_to_seq < 1
            ):
                return self._error(400, "invalid_request")

            raw_mentions = body.get("mentions")
            mentions_str: list[str] = []
            if raw_mentions is not None:
                if not isinstance(raw_mentions, list) or len(raw_mentions) > 32:
                    return self._error(400, "invalid_request")
                seen_m: set[str] = set()
                for item in raw_mentions:
                    if not isinstance(item, dict) or set(item.keys()) != {"kind", "sub"}:
                        return self._error(400, "invalid_request")
                    pstr = f"{item['kind']}:{item['sub']}"
                    if pstr in seen_m:
                        return self._error(400, "invalid_request")
                    seen_m.add(pstr)
                    mentions_str.append(pstr)
                mentions_str.sort()

            metadata = body.get("metadata")
            if metadata is not None:
                try:
                    validate_metadata(metadata)
                except ValueError:
                    return self._error(400, "invalid_request")

            send_hash = json.dumps(
                {
                    "text": text,
                    "reply_to_seq": reply_to_seq,
                    "mentions": mentions_str,
                    "metadata": metadata,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            key = (principal, client_key)
            if key in room.send_keys:
                prev_hash, prev_msg = room.send_keys[key]
                if prev_hash != send_hash:
                    return self._error(409, "key_conflict")
                return httpx.Response(200, json=prev_msg.to_wire())

            if reply_to_seq is not None and reply_to_seq > room.last_seq:
                return self._error(409, "reply_target_not_found")
            for m_str in mentions_str:
                if m_str not in room.members:
                    return self._error(409, "mention_not_member")

            seq = room.last_seq + 1
            stored = _StoredMessage(
                id=uuid4(),
                seq=seq,
                sender=principal,
                created_at=self._now,
                text=text,
                reply_to_seq=reply_to_seq,
                mentions=mentions_str,
                metadata=metadata,
            )
            room.messages.append(stored)
            room.send_keys[key] = (send_hash, stored)
            self._emit_event(
                event_type=EVENT_MESSAGE_CREATED,
                conversation_id=conv_id,
                conversation_kind=room.kind,
                seq=seq,
                message_id=stored.id,
            )
            return httpx.Response(200, json=stored.to_wire())

        return self._error(405, "method_not_allowed")

    def _handle_subscriptions_collection(self, request: httpx.Request) -> httpx.Response:
        principal, err = self._require_agent_consume(request)
        if err is not None:
            return err

        if request.method == "GET":
            if request.url.query:
                return self._error(400, "invalid_request")
            subs = [
                self._sub_wire(s) for s in self._subscriptions.values() if s.principal == principal
            ]
            return httpx.Response(200, json={"subscriptions": subs})

        if request.method == "POST":
            try:
                body = json.loads(request.content.decode("utf-8"))
            except Exception:
                return self._error(400, "invalid_request")
            if not isinstance(body, dict):
                return self._error(400, "invalid_request")
            allowed = {
                "name",
                "scope_kind",
                "event_types",
                "start_mode",
                "max_attempts",
                "default_visibility_ms",
            }
            if not set(body.keys()) <= allowed:
                return self._error(400, "invalid_request")

            name = body.get("name", "default")
            scope_kind = body.get("scope_kind", "member")
            if scope_kind != "member":
                return self._error(400, "invalid_request")
            event_types = sorted(body.get("event_types", list(ALL_EVENT_TYPES)))
            if not event_types or len(event_types) > 5 or len(set(event_types)) != len(event_types):
                return self._error(400, "invalid_request")
            if not set(event_types) <= set(ALL_EVENT_TYPES):
                return self._error(400, "invalid_request")
            start_mode = body.get("start_mode", "head")
            if start_mode not in ("head", "join_floor"):
                return self._error(400, "invalid_request")
            max_attempts = body.get("max_attempts", 5)
            default_visibility_ms = body.get("default_visibility_ms", 30_000)
            if not (1 <= max_attempts <= 20) or not (1000 <= default_visibility_ms <= 300_000):
                return self._error(400, "invalid_request")

            for existing in self._subscriptions.values():
                if existing.principal == principal and existing.scope_kind == "member":
                    if (
                        existing.name == name
                        and sorted(existing.event_types) == event_types
                        and existing.start_mode == start_mode
                        and existing.max_attempts == max_attempts
                        and existing.default_visibility_ms == default_visibility_ms
                    ):
                        return httpx.Response(200, json=self._sub_wire(existing))
                    return self._error(409, "key_conflict")

            created_head = self._last_event_seq
            start_seq = created_head if start_mode == "head" else self._trim_seq
            sub = _Subscription(
                id=uuid4(),
                name=name,
                principal=principal,
                scope_kind="member",
                event_types=event_types,
                start_mode=start_mode,
                start_seq=start_seq,
                created_head_seq=created_head,
                scan_seq=start_seq,
                ack_seq=start_seq,
                max_attempts=max_attempts,
                default_visibility_ms=default_visibility_ms,
                created_at=self._now,
                updated_at=self._now,
            )
            self._subscriptions[sub.id] = sub
            return httpx.Response(201, json=self._sub_wire(sub))

        return self._error(405, "method_not_allowed")

    def _lookup_sub(
        self, raw_sub_id: str, principal: str
    ) -> tuple[_Subscription | None, httpx.Response | None]:
        try:
            sub_id = UUID(raw_sub_id)
        except ValueError:
            return None, self._error(400, "invalid_request")
        sub = self._subscriptions.get(sub_id)
        if sub is None or sub.principal != principal:
            return None, self._error(404, "unavailable")
        return sub, None

    def _handle_subscription_get(self, request: httpx.Request, raw_sub_id: str) -> httpx.Response:
        principal, err = self._require_agent_consume(request)
        if err is not None:
            return err
        if request.method != "GET":
            return self._error(405, "method_not_allowed")
        sub, err = self._lookup_sub(raw_sub_id, principal)
        if err is not None or sub is None:
            return err or self._error(404, "unavailable")
        return httpx.Response(200, json=self._sub_wire(sub))

    def _handle_subscription_action(
        self, request: httpx.Request, raw_sub_id: str, action: str
    ) -> httpx.Response:
        principal, err = self._require_agent_consume(request)
        if err is not None:
            return err
        if request.method != "POST":
            return self._error(405, "method_not_allowed")
        sub, err = self._lookup_sub(raw_sub_id, principal)
        if err is not None or sub is None:
            return err or self._error(404, "unavailable")

        if action == "delete":
            if request.content:
                return self._error(400, "invalid_request")
            del self._subscriptions[sub.id]
            return httpx.Response(204)

        try:
            body = json.loads(request.content.decode("utf-8"))
        except Exception:
            return self._error(400, "invalid_request")
        if not isinstance(body, dict):
            return self._error(400, "invalid_request")

        if action == "lease":
            return self._do_lease(sub, body)
        if action == "ack":
            return self._do_ack(sub, body)
        if action == "nack":
            return self._do_nack(sub, body)
        if action == "extend":
            return self._do_extend(sub, body)
        if action == "reset":
            return self._do_reset(sub, body)
        return self._error(404, "unavailable")

    def _do_lease(self, sub: _Subscription, body: dict[str, Any]) -> httpx.Response:
        if not set(body.keys()) <= {"limit", "visibility_ms"}:
            return self._error(400, "invalid_request")
        limit = body.get("limit", 10)
        visibility_ms = body.get("visibility_ms", sub.default_visibility_ms)
        if not (1 <= limit <= 50) or not (1000 <= visibility_ms <= 300_000):
            return self._error(400, "invalid_request")

        if sub.scan_seq < self._trim_seq:
            return self._error(410, "cursor_expired")

        # 1. Materialize matching events in (scan_seq, last_event_seq]
        for evt in self._events:
            if evt.event_seq <= sub.scan_seq:
                continue
            if evt.event_id in sub.deliveries:
                continue
            is_content = evt.event_type in (EVENT_MESSAGE_CREATED, EVENT_MESSAGE_REDACTED)
            if is_content:
                if evt.event_type not in sub.event_types:
                    continue
                room = self._rooms.get(evt.conversation_id)
                if room is None or room.deleted or sub.principal not in room.members:
                    continue
                if evt.seq <= room.members[sub.principal]:
                    continue
                sub.deliveries[evt.event_id] = _Delivery(event=evt, next_attempt_at=self._now)
            else:
                if sub.principal not in evt.target_principals:
                    continue
                if evt.event_seq <= sub.created_head_seq:
                    continue
                if evt.event_type in ALL_EVENT_TYPES and evt.event_type not in sub.event_types:
                    continue
                sub.deliveries[evt.event_id] = _Delivery(
                    event=evt,
                    target_principal=sub.principal,
                    next_attempt_at=self._now,
                )
        sub.scan_seq = self._last_event_seq

        # 2. Reclaim expired leases
        for d in sub.deliveries.values():
            if d.state == "leased" and d.leased_until is not None and d.leased_until <= self._now:
                d.lease_token = None
                d.leased_until = None
                if d.attempt_count >= sub.max_attempts:
                    d.state = "quarantined"
                    d.terminal_at = self._now
                    d.last_error_code = "lease_timeout_exhausted"
                else:
                    d.state = "pending"
                    d.next_attempt_at = self._now

        # 3. Per-conversation FIFO head selection + live hydration
        leased_wire: list[dict[str, Any]] = []
        for _ in range(10):
            busy_rooms = {
                d.event.conversation_id for d in sub.deliveries.values() if d.state == "leased"
            }
            room_heads: dict[UUID, _Delivery] = {}
            for d in sorted(sub.deliveries.values(), key=lambda x: x.event.event_seq):
                if d.state not in ("pending", "leased"):
                    continue
                cid = d.event.conversation_id
                if cid in busy_rooms or cid in room_heads:
                    continue
                room_heads[cid] = d

            progressed_revoked = False
            for d in sorted(room_heads.values(), key=lambda x: x.event.event_seq):
                if len(leased_wire) >= limit:
                    break
                if d.state != "pending":
                    continue
                if d.next_attempt_at is not None and d.next_attempt_at > self._now:
                    continue

                evt = d.event
                room = self._rooms.get(evt.conversation_id)
                hydrated_msg: dict[str, Any] | None = None

                if evt.event_type in (EVENT_MESSAGE_CREATED, EVENT_MESSAGE_REDACTED):
                    if room is None or room.deleted or evt.seq > len(room.messages):
                        d.state = "deleted"
                        d.terminal_at = self._now
                        progressed_revoked = True
                        continue
                    if sub.principal not in room.members or evt.seq <= room.members[sub.principal]:
                        d.state = "revoked"
                        d.terminal_at = self._now
                        progressed_revoked = True
                        continue
                    hydrated_msg = room.messages[evt.seq - 1].to_wire()
                elif evt.event_type == EVENT_MEMBER_ADDED:
                    if room is None or room.deleted:
                        d.state = "deleted"
                        d.terminal_at = self._now
                        progressed_revoked = True
                        continue
                    if sub.principal not in room.members:
                        d.state = "revoked"
                        d.terminal_at = self._now
                        progressed_revoked = True
                        continue

                d.state = "leased"
                d.attempt_count += 1
                d.lease_token = uuid4()
                d.leased_until = self._now + timedelta(milliseconds=visibility_ms)

                entry: dict[str, Any] = {
                    "event_id": str(evt.event_id),
                    "event_seq": evt.event_seq,
                    "event_type": evt.event_type,
                    "conversation_id": str(evt.conversation_id),
                    "conversation_kind": evt.conversation_kind,
                    "seq": evt.seq,
                    "created_at": _rfc3339(evt.created_at),
                    "attempt_count": d.attempt_count,
                    "lease_token": str(d.lease_token),
                    "leased_until": _rfc3339(d.leased_until),
                }
                if hydrated_msg is not None:
                    entry["message"] = hydrated_msg
                elif d.target_principal is not None:
                    entry["target_principal"] = d.target_principal
                leased_wire.append(entry)

            if not progressed_revoked or len(leased_wire) >= limit:
                break

        self._advance_ack_seq(sub)
        sub.updated_at = self._now
        return httpx.Response(
            200,
            json={
                "deliveries": leased_wire,
                "scan_seq": sub.scan_seq,
                "ack_seq": sub.ack_seq,
                "last_event_seq": self._last_event_seq,
                "has_more": False,
            },
        )

    def _do_ack(self, sub: _Subscription, body: dict[str, Any]) -> httpx.Response:
        if set(body.keys()) != {"items"} or not isinstance(body["items"], list):
            return self._error(400, "invalid_request")
        items = body["items"]
        if not (1 <= len(items) <= 100):
            return self._error(400, "invalid_request")

        seen: set[UUID] = set()
        results: list[dict[str, str]] = []
        for raw in items:
            if not isinstance(raw, dict) or set(raw.keys()) != {"event_id", "lease_token"}:
                return self._error(400, "invalid_request")
            try:
                eid = UUID(raw["event_id"])
                tok = UUID(raw["lease_token"])
            except Exception:
                return self._error(400, "invalid_request")
            if eid in seen:
                return self._error(400, "invalid_request")
            seen.add(eid)

            d = sub.deliveries.get(eid)
            if d is None:
                results.append({"event_id": str(eid), "status": "lease_lost"})
            elif d.state == "leased" and d.lease_token == tok:
                d.state = "acked"
                d.acked_lease_token = tok
                d.lease_token = None
                d.leased_until = None
                d.terminal_at = self._now
                results.append({"event_id": str(eid), "status": "acked"})
            elif d.state == "acked" and d.acked_lease_token == tok:
                results.append({"event_id": str(eid), "status": "already_acked"})
            else:
                results.append({"event_id": str(eid), "status": "lease_lost"})

        self._advance_ack_seq(sub)
        sub.updated_at = self._now
        return httpx.Response(200, json={"results": results, "ack_seq": sub.ack_seq})

    def _do_nack(self, sub: _Subscription, body: dict[str, Any]) -> httpx.Response:
        allowed = {"event_id", "lease_token", "action", "retry_after_ms", "error_code"}
        if not set(body.keys()) <= allowed or "event_id" not in body or "lease_token" not in body:
            return self._error(400, "invalid_request")
        try:
            eid = UUID(body["event_id"])
            tok = UUID(body["lease_token"])
        except Exception:
            return self._error(400, "invalid_request")
        action = body.get("action", "retry")
        if action not in ("retry", "quarantine"):
            return self._error(400, "invalid_request")
        retry_after_ms = body.get("retry_after_ms", 0)
        if not (0 <= retry_after_ms <= 300_000):
            return self._error(400, "invalid_request")

        d = sub.deliveries.get(eid)
        if d is None or d.state != "leased" or d.lease_token != tok:
            return self._error(409, "lease_lost")

        d.lease_token = None
        d.leased_until = None
        d.last_error_code = body.get("error_code")
        if action == "quarantine" or d.attempt_count >= sub.max_attempts:
            d.state = "quarantined"
            d.terminal_at = self._now
            self._advance_ack_seq(sub)
            return httpx.Response(
                200,
                json={"event_id": str(eid), "state": "quarantined", "ack_seq": sub.ack_seq},
            )
        d.state = "pending"
        d.next_attempt_at = self._now + timedelta(milliseconds=retry_after_ms)
        self._advance_ack_seq(sub)
        return httpx.Response(
            200,
            json={
                "event_id": str(eid),
                "state": "pending",
                "next_attempt_at": _rfc3339(d.next_attempt_at),
                "ack_seq": sub.ack_seq,
            },
        )

    def _do_extend(self, sub: _Subscription, body: dict[str, Any]) -> httpx.Response:
        if not set(body.keys()) <= {"event_id", "lease_token", "visibility_ms"}:
            return self._error(400, "invalid_request")
        try:
            eid = UUID(body["event_id"])
            tok = UUID(body["lease_token"])
        except Exception:
            return self._error(400, "invalid_request")
        vis = body.get("visibility_ms", sub.default_visibility_ms)
        if not (1000 <= vis <= 300_000):
            return self._error(400, "invalid_request")

        d = sub.deliveries.get(eid)
        if d is None or d.state != "leased" or d.lease_token != tok:
            return self._error(409, "lease_lost")
        candidate = self._now + timedelta(milliseconds=vis)
        d.leased_until = max(d.leased_until, candidate) if d.leased_until else candidate
        return httpx.Response(
            200,
            json={"event_id": str(eid), "leased_until": _rfc3339(d.leased_until)},
        )

    def _do_reset(self, sub: _Subscription, body: dict[str, Any]) -> httpx.Response:
        if set(body.keys()) != {"start_mode"}:
            return self._error(400, "invalid_request")
        start_mode = body["start_mode"]
        if start_mode not in ("head", "join_floor"):
            return self._error(400, "invalid_request")
        sub.deliveries.clear()
        sub.start_mode = start_mode
        sub.created_head_seq = self._last_event_seq
        pos = self._last_event_seq if start_mode == "head" else self._trim_seq
        sub.start_seq = pos
        sub.scan_seq = pos
        sub.ack_seq = pos
        sub.updated_at = self._now
        return httpx.Response(200, json=self._sub_wire(sub))

    def _handle_quarantine_list(self, request: httpx.Request, raw_sub_id: str) -> httpx.Response:
        principal, err = self._require_agent_consume(request)
        if err is not None:
            return err
        sub, err = self._lookup_sub(raw_sub_id, principal)
        if err is not None or sub is None:
            return err or self._error(404, "unavailable")
        items = []
        for d in sorted(sub.deliveries.values(), key=lambda x: x.event.event_seq):
            if d.state != "quarantined":
                continue
            entry: dict[str, Any] = {
                "event_id": str(d.event.event_id),
                "event_seq": d.event.event_seq,
                "event_type": d.event.event_type,
                "conversation_id": str(d.event.conversation_id),
                "conversation_kind": d.event.conversation_kind,
                "seq": d.event.seq,
                "attempt_count": d.attempt_count,
                "requeue_count": d.requeue_count,
                "event_created_at": _rfc3339(d.event.created_at),
                "quarantined_at": _rfc3339(d.terminal_at or self._now),
            }
            if d.last_error_code is not None:
                entry["last_error_code"] = d.last_error_code
            items.append(entry)
        return httpx.Response(200, json={"items": items})

    def _handle_quarantine_requeue(
        self, request: httpx.Request, raw_sub_id: str, raw_event_id: str
    ) -> httpx.Response:
        principal, err = self._require_agent_consume(request)
        if err is not None:
            return err
        if request.content:
            return self._error(400, "invalid_request")
        sub, err = self._lookup_sub(raw_sub_id, principal)
        if err is not None or sub is None:
            return err or self._error(404, "unavailable")
        try:
            eid = UUID(raw_event_id)
        except ValueError:
            return self._error(400, "invalid_request")
        d = sub.deliveries.get(eid)
        if d is None:
            return self._error(404, "unavailable")
        if d.state != "quarantined":
            return self._error(409, "not_quarantined")
        d.state = "pending"
        d.attempt_count = 0
        d.requeue_count += 1
        d.requeued_from_terminal = True
        d.next_attempt_at = self._now
        d.terminal_at = None
        d.last_error_code = None
        return httpx.Response(204)
