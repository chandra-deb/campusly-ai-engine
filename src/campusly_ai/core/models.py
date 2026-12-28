"""Strict Pydantic allowlist models for AI -> Core responses."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Leader(BaseModel):
    """Group leader entry from Core's group registry."""

    model_config = ConfigDict(extra="forbid")

    sub: str
    name: str


class GroupContext(BaseModel):
    """Authoritative group metadata from Core."""

    model_config = ConfigDict(extra="forbid")

    group_id: str
    org_id: str
    conversation_id: UUID
    leaders: list[Leader] = Field(default_factory=list)
    activity_ids: list[int] = Field(default_factory=list)


class ActivitySession(BaseModel):
    """Public activity session time and venue."""

    model_config = ConfigDict(extra="forbid")

    starts_at: datetime
    ends_at: datetime | None = None
    venue: str | None = None


class PublicRelatedRole(BaseModel):
    """Strict C5 allowlist summary for a published role in a multi-role activity cluster."""

    model_config = ConfigDict(extra="forbid")

    id: int
    role_label: str
    status: str
    entry_mode: str
    registration_mode: str
    max_participants: int | None = None
    max_teams: int | None = None
    current_participants: int = 0
    confirmed_team_count: int = 0
    has_waitlist: bool = False
    requires_approval: bool = False
    registration_open: datetime | None = None
    registration_close: datetime | None = None
    start_date: datetime | None = None
    end_date: datetime | None = None
    eligible_session_ids: list[int] = Field(default_factory=list)


class PublicActivity(BaseModel):
    """Strict C5 allowlist view of a published Core activity."""

    model_config = ConfigDict(extra="forbid")

    id: int
    org_id: str
    title: str
    description: str | None = None
    category: str | None = None
    status: str
    parent_activity_id: int | None = None
    role_label: str | None = None
    related_roles: list[PublicRelatedRole] = Field(default_factory=list)
    sessions: list[ActivitySession] = Field(default_factory=list)
    registration_open: datetime | None = None
    registration_close: datetime | None = None
    max_participants: int | None = None
    remaining_spots: int | None = None
    has_waitlist: bool = False
    waitlist_length: int | None = None
    registration_mode: str = "individual"
    team_size_min: int | None = None
    team_size_max: int | None = None
    stamp_rules: list[str] = Field(default_factory=list)


class ActivityRef(BaseModel):
    """Minimal published activity search match."""

    model_config = ConfigDict(extra="forbid")

    id: int
    org_id: str
    title: str


class AgentCredential(BaseModel):
    """Short-lived Ed25519 agent Messaging credential."""

    model_config = ConfigDict(extra="forbid")

    token: str
    expires_at: datetime
