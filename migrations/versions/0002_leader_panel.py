"""Support manual knowledge items, audit fields, and removal/retraction conflict close reasons.

Revision ID: 0002_leader_panel
Revises: 0001_initial
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_leader_panel"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "knowledge_items",
        sa.Column("source_kind", sa.Text(), server_default=sa.text("'chat'"), nullable=False),
    )
    op.add_column("knowledge_items", sa.Column("removed_by", sa.Text(), nullable=True))
    op.alter_column(
        "knowledge_items",
        "source_message_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.alter_column(
        "knowledge_items",
        "source_seq",
        existing_type=sa.BigInteger(),
        nullable=True,
    )
    op.create_check_constraint(
        "ck_knowledge_items_source_kind",
        "knowledge_items",
        "source_kind IN ('chat', 'manual')",
    )
    op.create_check_constraint(
        "ck_knowledge_items_source_pair",
        "knowledge_items",
        "(source_kind = 'chat' AND source_message_id IS NOT NULL AND source_seq IS NOT NULL) "
        "OR (source_kind = 'manual' AND source_message_id IS NULL AND source_seq IS NULL)",
    )

    op.add_column("escalations", sa.Column("closed_by", sa.Text(), nullable=True))
    op.add_column(
        "escalations",
        sa.Column("resolution", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.drop_constraint("ck_escalations_closed_reason", "escalations", type_="check")
    op.create_check_constraint(
        "ck_escalations_closed_reason",
        "escalations",
        "closed_reason IS NULL OR closed_reason IN "
        "('leader_replied', 'answered', 'dismissed', 'resolved', 'item_removed', 'retracted')",
    )


def downgrade() -> None:
    # Non-destructive downgrade: fails safely if manual knowledge items or
    # item_removed/retracted escalations exist rather than deleting rows.
    op.drop_constraint("ck_escalations_closed_reason", "escalations", type_="check")
    op.create_check_constraint(
        "ck_escalations_closed_reason",
        "escalations",
        "closed_reason IS NULL OR closed_reason IN "
        "('leader_replied', 'answered', 'dismissed', 'resolved')",
    )
    op.drop_column("escalations", "resolution")
    op.drop_column("escalations", "closed_by")

    op.drop_constraint("ck_knowledge_items_source_pair", "knowledge_items", type_="check")
    op.drop_constraint("ck_knowledge_items_source_kind", "knowledge_items", type_="check")
    op.alter_column(
        "knowledge_items",
        "source_seq",
        existing_type=sa.BigInteger(),
        nullable=False,
    )
    op.alter_column(
        "knowledge_items",
        "source_message_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )
    op.drop_column("knowledge_items", "removed_by")
    op.drop_column("knowledge_items", "source_kind")
