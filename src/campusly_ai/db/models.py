"""SQLAlchemy 2.x ORM models for the Campusly AI Engine."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Shared declarative base for AI Engine tables."""


class Group(Base):
    """Registered Campusly messaging group served by an assistant principal."""

    __tablename__ = "groups"
    __table_args__ = (
        CheckConstraint("mode IN ('auto', 'mention_only', 'off')", name="ck_groups_mode"),
        CheckConstraint("agent_joined_seq >= 0", name="ck_groups_agent_joined_seq"),
        CheckConstraint("cursor_seq >= 0", name="ck_groups_cursor_seq"),
        Index("ix_groups_org_id", "org_id"),
        Index("ix_groups_agent_sub", "agent_sub"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    org_id: Mapped[str] = mapped_column(Text, nullable=False)
    conversation_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), unique=True, nullable=False)
    agent_sub: Mapped[str] = mapped_column(Text, nullable=False)
    agent_joined_seq: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    cursor_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    mode: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'auto'"))
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    needs_resync: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ProcessedEvent(Base):
    """Transactional F8 at-least-once deduplication ledger keyed by (subscription_id, event_id)."""

    __tablename__ = "processed_events"
    __table_args__ = (Index("ix_processed_events_processed_at", "processed_at"),)

    subscription_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    event_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Run(Base):
    """PostgreSQL-backed leased and fenced run queue."""

    __tablename__ = "runs"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('question', 'leader_statement', 'activity_recheck')",
            name="ck_runs_kind",
        ),
        CheckConstraint(
            "(kind = 'activity_recheck' AND activity_id IS NOT NULL) "
            "OR (kind <> 'activity_recheck' AND activity_id IS NULL)",
            name="ck_runs_activity_recheck_pair",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'done', 'failed')", name="ck_runs_status"
        ),
        CheckConstraint(
            "(lease_token IS NULL) = (leased_until IS NULL)", name="ck_runs_lease_pair"
        ),
        Index("ix_runs_status_not_before", "status", "not_before"),
        Index("ix_runs_group_status", "group_id", "status"),
        Index(
            "uq_runs_pending_activity_recheck",
            "group_id",
            "activity_id",
            unique=True,
            postgresql_where=text("kind = 'activity_recheck' AND status = 'pending'"),
        ),
        Index(
            "ix_runs_terminal_updated_at",
            "updated_at",
            postgresql_where=text("status IN ('done', 'failed')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    group_id: Mapped[str] = mapped_column(
        Text, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    activity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    sender: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'pending'"))
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    lease_token: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class KnowledgeItem(Base):
    """Org- and group-scoped knowledge extracted from leader statements."""

    __tablename__ = "knowledge_items"
    __table_args__ = (
        CheckConstraint("status IN ('answer', 'pending')", name="ck_knowledge_items_status"),
        CheckConstraint("source_kind IN ('chat', 'manual')", name="ck_knowledge_items_source_kind"),
        CheckConstraint(
            "(source_kind = 'chat' AND source_message_id IS NOT NULL AND source_seq IS NOT NULL) "
            "OR (source_kind = 'manual' AND source_message_id IS NULL AND source_seq IS NULL)",
            name="ck_knowledge_items_source_pair",
        ),
        Index(
            "ix_knowledge_active_org_activity",
            "org_id",
            "activity_id",
            postgresql_where=text("superseded_by IS NULL AND removed_at IS NULL"),
        ),
        Index("ix_knowledge_group_source_msg", "group_id", "source_message_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    org_id: Mapped[str] = mapped_column(Text, nullable=False)
    group_id: Mapped[str] = mapped_column(
        Text, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False
    )
    activity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    source_kind: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'chat'"))
    source_message_id: Mapped[UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    source_seq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    author_sub: Mapped[str] = mapped_column(Text, nullable=False)
    stated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    superseded_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("knowledge_items.id", ondelete="SET NULL"), nullable=True
    )
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    removed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class Escalation(Base):
    """Open or closed leader escalations (unanswered questions or detected conflicts)."""

    __tablename__ = "escalations"
    __table_args__ = (
        CheckConstraint("kind IN ('question', 'conflict')", name="ck_escalations_kind"),
        CheckConstraint("status IN ('open', 'closed')", name="ck_escalations_status"),
        CheckConstraint(
            "closed_reason IS NULL OR closed_reason IN "
            "('leader_replied', 'answered', 'dismissed', 'resolved', "
            "'item_removed', 'retracted')",
            name="ck_escalations_closed_reason",
        ),
        CheckConstraint(
            "(origin = 'chat' AND conflict_key IS NULL) "
            "OR (origin = 'activity_recheck' AND conflict_key IS NOT NULL "
            "AND kind = 'conflict' AND activity_id IS NOT NULL)",
            name="ck_escalations_origin",
        ),
        UniqueConstraint("group_id", "kind", "message_id", name="uq_escalations_group_kind_msg"),
        Index("ix_escalations_group_status", "group_id", "status"),
        Index(
            "uq_escalations_open_recheck",
            "group_id",
            "conflict_key",
            unique=True,
            postgresql_where=text("origin = 'activity_recheck' AND status = 'open'"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    group_id: Mapped[str] = mapped_column(
        Text, ForeignKey("groups.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'chat'"))
    conflict_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    message_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    message_seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    asker_sub: Mapped[str | None] = mapped_column(Text, nullable=True)
    activity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    topic: Mapped[str] = mapped_column(Text, nullable=False)
    knowledge_item_ids: Mapped[list[int]] = mapped_column(
        ARRAY(BigInteger), nullable=False, server_default=text("'{}'::bigint[]")
    )
    conflict_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'open'"))
    closed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    closed_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolution: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
