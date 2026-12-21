"""Frozen Messaging Schema v6 (F8) wire models and strict client-side validators."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

CLIENT_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SUB_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
PRINCIPAL_STRING_RE = re.compile(r"^(human|agent|service):[A-Za-z0-9._-]{1,128}$")

MAX_TEXT_BYTES = 8192
MAX_METADATA_BYTES = 4096
MAX_METADATA_DEPTH = 6
MAX_METADATA_KEYS = 64
MAX_METADATA_KEY_BYTES = 64
MAX_METADATA_ARRAY_LEN = 64
MAX_METADATA_NODES = 128
MAX_SAFE_INT = (1 << 53) - 1

EVENT_MESSAGE_CREATED = "message.created.v1"
EVENT_MESSAGE_REDACTED = "message.redacted.v1"
EVENT_CONVERSATION_DELETED = "conversation.deleted.v1"
EVENT_MEMBER_ADDED = "member.added.v1"
EVENT_MEMBER_REMOVED = "member.removed.v1"

ALL_EVENT_TYPES: tuple[str, ...] = (
    EVENT_MESSAGE_CREATED,
    EVENT_MESSAGE_REDACTED,
    EVENT_CONVERSATION_DELETED,
    EVENT_MEMBER_ADDED,
    EVENT_MEMBER_REMOVED,
)


def _has_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def validate_client_key(client_key: str) -> None:
    """Validate Messaging client_key pattern."""
    if not CLIENT_KEY_RE.fullmatch(client_key):
        raise ValueError("client_key must match ^[A-Za-z0-9._-]{1,128}$")


def validate_text(text: str) -> None:
    """Validate Messaging SendInput.text bounds."""
    if not text.strip():
        raise ValueError("text must be nonblank")
    if "\x00" in text or _has_surrogate(text):
        raise ValueError("text must not contain NUL or lone UTF-16 surrogates")
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ValueError(f"text exceeds {MAX_TEXT_BYTES} UTF-8 bytes")


def validate_metadata(metadata: Any) -> None:
    """Enforce Messaging Schema v5/v6 SendInput.metadata bounds strictly."""
    if not isinstance(metadata, dict):
        raise ValueError("metadata must be a JSON object")

    total_keys = 0
    total_nodes = 0

    def walk(node: Any, depth: int) -> None:
        nonlocal total_keys, total_nodes
        total_nodes += 1
        if total_nodes > MAX_METADATA_NODES:
            raise ValueError(f"metadata exceeds {MAX_METADATA_NODES} total nodes")

        if node is None or isinstance(node, bool):
            return
        if isinstance(node, int):
            if abs(node) > MAX_SAFE_INT:
                raise ValueError(f"metadata integer out of safe range (|n| <= {MAX_SAFE_INT})")
            return
        if isinstance(node, float):
            raise ValueError("metadata must not contain floats; use integers only")
        if isinstance(node, str):
            if "\x00" in node or _has_surrogate(node):
                raise ValueError("metadata string contains NUL or lone UTF-16 surrogate")
            return
        if isinstance(node, list):
            if depth > MAX_METADATA_DEPTH:
                raise ValueError(f"metadata nesting depth exceeds {MAX_METADATA_DEPTH}")
            if len(node) > MAX_METADATA_ARRAY_LEN:
                raise ValueError(f"metadata array exceeds {MAX_METADATA_ARRAY_LEN} items")
            for item in node:
                walk(item, depth + 1)
            return
        if isinstance(node, dict):
            if depth > MAX_METADATA_DEPTH:
                raise ValueError(f"metadata nesting depth exceeds {MAX_METADATA_DEPTH}")
            for k, v in node.items():
                if not isinstance(k, str):
                    raise ValueError("metadata object keys must be strings")
                if "\x00" in k or _has_surrogate(k):
                    raise ValueError("metadata key contains NUL or lone UTF-16 surrogate")
                key_len = len(k.encode("utf-8"))
                if key_len < 1 or key_len > MAX_METADATA_KEY_BYTES:
                    raise ValueError(
                        f"metadata key length must be 1..{MAX_METADATA_KEY_BYTES} bytes"
                    )
                total_keys += 1
                if total_keys > MAX_METADATA_KEYS:
                    raise ValueError(f"metadata exceeds {MAX_METADATA_KEYS} total keys")
                walk(v, depth + 1)
            return
        raise ValueError(f"metadata contains unsupported JSON type: {type(node).__name__}")

    walk(metadata, 1)

    canonical = json.dumps(
        metadata,
        separators=(",", ":"),
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")
    if len(canonical) > MAX_METADATA_BYTES:
        raise ValueError(f"metadata canonical JSON exceeds {MAX_METADATA_BYTES} UTF-8 bytes")


class Principal(BaseModel):
    """Typed principal object used in SendInput.mentions."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["human", "agent", "service"]
    sub: str = Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")

    @property
    def as_string(self) -> str:
        return f"{self.kind}:{self.sub}"


class ChatMessage(BaseModel):
    """Canonical Messaging Schema v5/v6 message (normal or redacted tombstone)."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    seq: int = Field(ge=1)
    sender: str = Field(pattern=r"^(human|agent|service):[A-Za-z0-9._-]{1,128}$")
    created_at: datetime
    text: str | None = None
    reply_to_seq: int | None = Field(default=None, ge=1)
    mentions: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] | None = None
    redacted_at: datetime | None = None

    @model_validator(mode="after")
    def _check_tombstone_shape(self) -> ChatMessage:
        if self.redacted_at is not None:
            if (
                self.text is not None
                or self.reply_to_seq is not None
                or len(self.mentions) > 0
                or self.metadata is not None
            ):
                raise ValueError(
                    "Redacted tombstone must omit text, reply_to_seq, mentions, and metadata"
                )
        elif self.text is None or not self.text.strip():
            raise ValueError("Non-redacted message must include nonblank text")
        return self

    @property
    def kind(self) -> str:
        return self.sender.split(":", 1)[0]

    @property
    def sub(self) -> str:
        return self.sender.split(":", 1)[1]

    @property
    def is_redacted(self) -> bool:
        return self.redacted_at is not None


class HistoryResponse(BaseModel):
    """Response from GET /v1/conversations/{id}/messages."""

    model_config = ConfigDict(extra="forbid")

    messages: list[ChatMessage]
    last_seq: int = Field(ge=0)


class Subscription(BaseModel):
    """Response schema for a Schema v6 durable consumer subscription."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    name: str
    principal: str
    scope_kind: Literal["member", "app"]
    event_types: list[str]
    start_mode: Literal["head", "join_floor"]
    start_seq: int = Field(ge=0)
    created_head_seq: int = Field(ge=0)
    scan_seq: int = Field(ge=0)
    ack_seq: int = Field(ge=0)
    trim_seq: int = Field(ge=0)
    last_event_seq: int = Field(ge=0)
    cursor_expired: bool
    lag_events: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    active_leases: int = Field(ge=0)
    quarantined_count: int = Field(ge=0)
    max_attempts: int = Field(ge=1, le=20)
    default_visibility_ms: int = Field(ge=1000, le=300000)
    created_at: datetime
    updated_at: datetime


class SubscriptionList(BaseModel):
    """Response from GET /v1/subscriptions."""

    model_config = ConfigDict(extra="forbid")

    subscriptions: list[Subscription]


class LeasedDelivery(BaseModel):
    """One leased durable event delivery from POST /v1/subscriptions/{sub_id}/lease.

    Note: `event_type` is intentionally typed as `str` so unknown future event types
    deserialize cleanly and can be safely ignored/acked per Schema v6 forward-compatibility.
    """

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    event_seq: int = Field(ge=1)
    event_type: str
    conversation_id: UUID
    conversation_kind: Literal["direct", "group"]
    seq: int = Field(ge=0)
    created_at: datetime
    attempt_count: int = Field(ge=1)
    lease_token: UUID
    leased_until: datetime
    target_principal: str | None = None
    message: ChatMessage | None = None


class LeaseResponse(BaseModel):
    """Response from POST /v1/subscriptions/{sub_id}/lease."""

    model_config = ConfigDict(extra="forbid")

    deliveries: list[LeasedDelivery]
    scan_seq: int = Field(ge=0)
    ack_seq: int = Field(ge=0)
    last_event_seq: int = Field(ge=0)
    has_more: bool


class AckItem(BaseModel):
    """One lease-fenced ack item."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    lease_token: UUID


class AckResult(BaseModel):
    """Per-item status from POST /v1/subscriptions/{sub_id}/ack."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    status: Literal["acked", "already_acked", "lease_lost"]


class AckResponse(BaseModel):
    """Response from POST /v1/subscriptions/{sub_id}/ack."""

    model_config = ConfigDict(extra="forbid")

    results: list[AckResult]
    ack_seq: int = Field(ge=0)


class NackResponse(BaseModel):
    """Response from POST /v1/subscriptions/{sub_id}/nack."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    state: Literal["pending", "quarantined"]
    next_attempt_at: datetime | None = None
    ack_seq: int = Field(ge=0)


class ExtendResponse(BaseModel):
    """Response from POST /v1/subscriptions/{sub_id}/extend."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    leased_until: datetime


class QuarantinedDelivery(BaseModel):
    """One quarantined delivery from GET /v1/subscriptions/{sub_id}/quarantine."""

    model_config = ConfigDict(extra="forbid")

    event_id: UUID
    event_seq: int = Field(ge=1)
    event_type: str
    conversation_id: UUID
    conversation_kind: Literal["direct", "group"]
    seq: int = Field(ge=0)
    attempt_count: int = Field(ge=0)
    requeue_count: int = Field(ge=0)
    event_created_at: datetime
    quarantined_at: datetime
    last_error_code: str | None = None


class QuarantinePage(BaseModel):
    """Response from GET /v1/subscriptions/{sub_id}/quarantine."""

    model_config = ConfigDict(extra="forbid")

    items: list[QuarantinedDelivery]
    next_cursor: str | None = None
