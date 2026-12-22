"""Support M4 activity conflict recheck runs/escalations, resync flag, and retention index.

Revision ID: 0003_m4_recheck_retention
Revises: 0002_leader_panel
Create Date: 2026-12-22
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_m4_recheck_retention"
down_revision: str | None = "0002_leader_panel"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Track pending history resync after F8 410 cursor_expired resets.
    op.add_column(
        "groups",
        sa.Column(
            "needs_resync",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )

    # 2. Extend runs for coalesced activity_recheck jobs and fast terminal retention sweeps.
    op.add_column("runs", sa.Column("activity_id", sa.Integer(), nullable=True))
    op.drop_constraint("ck_runs_kind", "runs", type_="check")
    op.create_check_constraint(
        "ck_runs_kind",
        "runs",
        "kind IN ('question', 'leader_statement', 'activity_recheck')",
    )
    op.create_check_constraint(
        "ck_runs_activity_recheck_pair",
        "runs",
        "(kind = 'activity_recheck' AND activity_id IS NOT NULL) "
        "OR (kind <> 'activity_recheck' AND activity_id IS NULL)",
    )
    op.create_index(
        "uq_runs_pending_activity_recheck",
        "runs",
        ["group_id", "activity_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'activity_recheck' AND status = 'pending'"),
    )
    op.create_index(
        "ix_runs_terminal_updated_at",
        "runs",
        ["updated_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('done', 'failed')"),
    )

    # 3. Additive origin + conflict_key on escalations so activity_recheck conflicts
    #    can reopen after earlier closures and cover manual items without breaking
    #    existing M1/M2 uq_escalations_group_kind_msg or cams-h5 wire compatibility.
    op.add_column(
        "escalations",
        sa.Column("origin", sa.Text(), server_default=sa.text("'chat'"), nullable=False),
    )
    op.add_column("escalations", sa.Column("conflict_key", sa.Text(), nullable=True))
    op.create_check_constraint(
        "ck_escalations_origin",
        "escalations",
        "(origin = 'chat' AND conflict_key IS NULL) "
        "OR (origin = 'activity_recheck' AND conflict_key IS NOT NULL "
        "AND kind = 'conflict' AND activity_id IS NOT NULL)",
    )
    op.create_index(
        "uq_escalations_open_recheck",
        "escalations",
        ["group_id", "conflict_key"],
        unique=True,
        postgresql_where=sa.text("origin = 'activity_recheck' AND status = 'open'"),
    )


def downgrade() -> None:
    # Non-destructive downgrade: refuses safely if M4 activity_recheck rows exist
    # rather than silently deleting rows.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM runs WHERE kind = 'activity_recheck') THEN
                RAISE EXCEPTION 'Cannot downgrade 0003 while activity_recheck runs exist';
            END IF;
            IF EXISTS (SELECT 1 FROM escalations WHERE origin = 'activity_recheck') THEN
                RAISE EXCEPTION 'Cannot downgrade 0003 while activity_recheck escalations exist';
            END IF;
            IF EXISTS (SELECT 1 FROM groups WHERE needs_resync) THEN
                RAISE EXCEPTION 'Cannot downgrade 0003 while groups have pending needs_resync';
            END IF;
        END $$;
        """
    )

    op.drop_index("uq_escalations_open_recheck", table_name="escalations")
    op.drop_constraint("ck_escalations_origin", "escalations", type_="check")
    op.drop_column("escalations", "conflict_key")
    op.drop_column("escalations", "origin")

    op.drop_index("ix_runs_terminal_updated_at", table_name="runs")
    op.drop_index("uq_runs_pending_activity_recheck", table_name="runs")
    op.drop_constraint("ck_runs_activity_recheck_pair", "runs", type_="check")
    op.drop_constraint("ck_runs_kind", "runs", type_="check")
    op.create_check_constraint(
        "ck_runs_kind",
        "runs",
        "kind IN ('question', 'leader_statement')",
    )
    op.drop_column("runs", "activity_id")

    op.drop_column("groups", "needs_resync")
