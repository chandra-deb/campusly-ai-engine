"""Add V2 Personal Assistant DM, proposals, revisions, and Personal DM run execution support.

Revision ID: 0004_v2_personal_assistant
Revises: 0003_m4_recheck_retention
Create Date: 2026-12-23
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004_v2_personal_assistant"
down_revision: str | None = "0003_m4_recheck_retention"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Dedicated per-organizer Personal Assistant DMs (`human:<user_id> <-> agent:pa-<user_id>`).
    op.create_table(
        "personal_dms",
        sa.Column("user_id", sa.Text(), primary_key=True),
        sa.Column(
            "conversation_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            unique=True,
        ),
        sa.Column("agent_sub", sa.Text(), nullable=False, unique=True),
        sa.Column(
            "agent_joined_seq",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "cursor_seq",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "needs_resync",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "agent_sub = 'pa-' || user_id",
            name="ck_personal_dms_agent_sub",
        ),
        sa.CheckConstraint("agent_joined_seq >= 0", name="ck_personal_dms_agent_joined_seq"),
        sa.CheckConstraint("cursor_seq >= 0", name="ck_personal_dms_cursor_seq"),
    )

    # 2. Multi-turn proposals with at most one active editable proposal per organizer.
    op.create_table(
        "proposals",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("owner_user_id", sa.Text(), nullable=False),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("org_name", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "current_revision",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'pending_approval'"),
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("cloned_from_activity_id", sa.Integer(), nullable=True),
        sa.Column("cloned_from_title", sa.Text(), nullable=True),
        sa.Column(
            "preferred_variant",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'execute'"),
        ),
        sa.Column("locked_variant", sa.Text(), nullable=True),
        sa.Column("decision", sa.Text(), nullable=True),
        sa.Column("decided_variant", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("receipt_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("execution_result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint("org_id >= 1", name="ck_proposals_org_id"),
        sa.CheckConstraint("current_revision >= 1", name="ck_proposals_current_revision"),
        sa.CheckConstraint(
            "status IN ('pending_approval', 'superseded', 'executing', "
            "'executed', 'cancelled', 'failed', 'expired')",
            name="ck_proposals_status",
        ),
        sa.CheckConstraint(
            "preferred_variant IN ('publish', 'draft', 'execute')",
            name="ck_proposals_preferred_variant",
        ),
        sa.CheckConstraint(
            "locked_variant IS NULL OR locked_variant IN ('publish', 'draft', 'execute')",
            name="ck_proposals_locked_variant",
        ),
        sa.CheckConstraint(
            "decision IS NULL OR decision IN ('approve', 'cancel')",
            name="ck_proposals_decision",
        ),
        sa.CheckConstraint(
            "decided_variant IS NULL OR decided_variant IN ('publish', 'draft', 'execute')",
            name="ck_proposals_decided_variant",
        ),
    )
    op.create_index(
        "uq_proposals_active_owner",
        "proposals",
        ["owner_user_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending_approval', 'executing')"),
    )
    op.create_index(
        "ix_proposals_owner_updated",
        "proposals",
        ["owner_user_id", "updated_at"],
        unique=False,
    )
    op.create_index(
        "ix_proposals_terminal_updated",
        "proposals",
        ["updated_at"],
        unique=False,
        postgresql_where=sa.text(
            "status IN ('superseded', 'executed', 'cancelled', 'failed', 'expired')"
        ),
    )
    op.create_index(
        "ix_proposals_pending_expires",
        "proposals",
        ["expires_at"],
        unique=False,
        postgresql_where=sa.text("status = 'pending_approval'"),
    )

    # 3. Immutable per-revision proposal snapshots (`r1 -> r2 -> r3`) with canonical C7 hashes.
    op.create_table(
        "proposal_revisions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "proposal_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("proposals.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'pending_approval'"),
        ),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("actions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("allowed_variants", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("preferred_variant", sa.Text(), nullable=False),
        sa.Column(
            "publish_blockers",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "warnings",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "changes_from_previous",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "expected_versions",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "hydrated_entities",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("content_hashes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("posted_message_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("proposal_id", "revision", name="uq_proposal_revisions_proposal_rev"),
        sa.CheckConstraint("revision >= 1", name="ck_proposal_revisions_revision"),
        sa.CheckConstraint(
            "status IN ('pending_approval', 'superseded', 'executing', "
            "'executed', 'cancelled', 'failed', 'expired')",
            name="ck_proposal_revisions_status",
        ),
        sa.CheckConstraint(
            "preferred_variant IN ('publish', 'draft', 'execute')",
            name="ck_proposal_revisions_preferred_variant",
        ),
    )
    op.create_index(
        "ix_proposal_revisions_proposal_id",
        "proposal_revisions",
        ["proposal_id"],
        unique=False,
    )

    # 4. Extend `runs` for Personal DM coalescing, per-DM serialization, and confirmation delivery.
    op.alter_column("runs", "group_id", existing_type=sa.Text(), nullable=True)
    op.add_column(
        "runs",
        sa.Column(
            "personal_dm_user_id",
            sa.Text(),
            sa.ForeignKey("personal_dms.user_id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.drop_constraint("ck_runs_kind", "runs", type_="check")
    op.create_check_constraint(
        "ck_runs_kind",
        "runs",
        "kind IN ('question', 'leader_statement', 'activity_recheck', "
        "'personal_dm_turn', 'personal_dm_confirmation')",
    )
    op.create_check_constraint(
        "ck_runs_target_scope",
        "runs",
        "(kind IN ('question', 'leader_statement', 'activity_recheck') "
        "AND group_id IS NOT NULL AND personal_dm_user_id IS NULL) "
        "OR (kind IN ('personal_dm_turn', 'personal_dm_confirmation') "
        "AND personal_dm_user_id IS NOT NULL AND group_id IS NULL)",
    )
    op.create_index(
        "ix_runs_personal_dm_status",
        "runs",
        ["personal_dm_user_id", "status"],
        unique=False,
        postgresql_where=sa.text("personal_dm_user_id IS NOT NULL"),
    )


def downgrade() -> None:
    # Non-destructive downgrade: refuse safely if any V2 rows exist rather than silently deleting.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM runs
                WHERE personal_dm_user_id IS NOT NULL
                   OR kind IN ('personal_dm_turn', 'personal_dm_confirmation')
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade 0004 while personal_dm runs exist';
            END IF;
            IF EXISTS (SELECT 1 FROM proposal_revisions) THEN
                RAISE EXCEPTION 'Cannot downgrade 0004 while proposal_revisions exist';
            END IF;
            IF EXISTS (SELECT 1 FROM proposals) THEN
                RAISE EXCEPTION 'Cannot downgrade 0004 while proposals exist';
            END IF;
            IF EXISTS (SELECT 1 FROM personal_dms) THEN
                RAISE EXCEPTION 'Cannot downgrade 0004 while personal_dms exist';
            END IF;
        END $$;
        """
    )

    op.drop_index("ix_runs_personal_dm_status", table_name="runs")
    op.drop_constraint("ck_runs_target_scope", "runs", type_="check")
    op.drop_constraint("ck_runs_kind", "runs", type_="check")
    op.create_check_constraint(
        "ck_runs_kind",
        "runs",
        "kind IN ('question', 'leader_statement', 'activity_recheck')",
    )
    op.drop_column("runs", "personal_dm_user_id")
    op.alter_column("runs", "group_id", existing_type=sa.Text(), nullable=False)

    op.drop_index("ix_proposal_revisions_proposal_id", table_name="proposal_revisions")
    op.drop_table("proposal_revisions")

    op.drop_index("ix_proposals_pending_expires", table_name="proposals")
    op.drop_index("ix_proposals_terminal_updated", table_name="proposals")
    op.drop_index("ix_proposals_owner_updated", table_name="proposals")
    op.drop_index("uq_proposals_active_owner", table_name="proposals")
    op.drop_table("proposals")

    op.drop_table("personal_dms")
