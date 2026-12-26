"""Add V3-M2 Command Center member-request proposals, knowledge client_key idempotency, and inbound DM cards.

Revision ID: 0005_v3_m2_command_center
Revises: 0004_v2_personal_assistant
Create Date: 2026-12-26
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_v3_m2_command_center"
down_revision: str | None = "0004_v2_personal_assistant"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Extend `proposals` for independent Member -> President approval handoffs (`origin='member_request'`).
    op.add_column(
        "proposals",
        sa.Column(
            "origin",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'self'"),
        ),
    )
    op.add_column(
        "proposals",
        sa.Column("requested_by_user_id", sa.Text(), nullable=True),
    )
    op.add_column(
        "proposals",
        sa.Column("requested_by_name", sa.Text(), nullable=True),
    )
    op.add_column(
        "proposals",
        sa.Column("request_reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "proposals",
        sa.Column("source_proposal_id", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_proposals_origin",
        "proposals",
        "origin IN ('self', 'member_request')",
    )

    # Narrow `uq_proposals_active_owner` strictly to `origin = 'self'` so incoming member requests
    # never clobber the Real President's own conversational draft.
    op.drop_index("uq_proposals_active_owner", table_name="proposals")
    op.create_index(
        "uq_proposals_active_owner",
        "proposals",
        ["owner_user_id"],
        unique=True,
        postgresql_where=sa.text("origin = 'self' AND status IN ('pending_approval', 'executing')"),
    )
    op.create_index(
        "uq_proposals_source_proposal_id",
        "proposals",
        ["source_proposal_id"],
        unique=True,
        postgresql_where=sa.text("source_proposal_id IS NOT NULL"),
    )
    op.create_index(
        "idx_proposals_member_request_open",
        "proposals",
        ["requested_by_user_id", "org_id"],
        unique=False,
        postgresql_where=sa.text(
            "origin = 'member_request' AND status IN ('pending_approval', 'executing')"
        ),
    )

    # 2. Add optional idempotency `client_key` to `knowledge_items` with partial unique index.
    op.add_column(
        "knowledge_items",
        sa.Column("client_key", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "ck_knowledge_items_client_key",
        "knowledge_items",
        "client_key IS NULL OR client_key ~ '^[A-Za-z0-9._-]{1,128}$'",
    )
    op.create_index(
        "uq_knowledge_items_group_client_key",
        "knowledge_items",
        ["group_id", "client_key"],
        unique=True,
        postgresql_where=sa.text("client_key IS NOT NULL"),
    )

    # 3. Extend `runs` check constraints for `'personal_dm_inbound_card'`.
    op.drop_constraint("ck_runs_target_scope", "runs", type_="check")
    op.drop_constraint("ck_runs_kind", "runs", type_="check")
    op.create_check_constraint(
        "ck_runs_kind",
        "runs",
        "kind IN ('question', 'leader_statement', 'activity_recheck', "
        "'personal_dm_turn', 'personal_dm_confirmation', 'personal_dm_inbound_card')",
    )
    op.create_check_constraint(
        "ck_runs_target_scope",
        "runs",
        "(kind IN ('question', 'leader_statement', 'activity_recheck') "
        "AND group_id IS NOT NULL AND personal_dm_user_id IS NULL) "
        "OR (kind IN ('personal_dm_turn', 'personal_dm_confirmation', 'personal_dm_inbound_card') "
        "AND personal_dm_user_id IS NOT NULL AND group_id IS NULL)",
    )


def downgrade() -> None:
    # Non-destructive downgrade: refuse safely if any V3-M2 data exists rather than silently deleting.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM runs WHERE kind = 'personal_dm_inbound_card'
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade 0005 while personal_dm_inbound_card runs exist';
            END IF;
            IF EXISTS (
                SELECT 1 FROM knowledge_items WHERE client_key IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade 0005 while knowledge_items.client_key values exist';
            END IF;
            IF EXISTS (
                SELECT 1 FROM proposals
                WHERE origin <> 'self'
                   OR requested_by_user_id IS NOT NULL
                   OR requested_by_name IS NOT NULL
                   OR request_reason IS NOT NULL
                   OR source_proposal_id IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade 0005 while member_request proposal data exists';
            END IF;
        END $$;
        """
    )

    op.drop_constraint("ck_runs_target_scope", "runs", type_="check")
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

    op.drop_index("uq_knowledge_items_group_client_key", table_name="knowledge_items")
    op.drop_constraint("ck_knowledge_items_client_key", "knowledge_items", type_="check")
    op.drop_column("knowledge_items", "client_key")

    op.drop_index("idx_proposals_member_request_open", table_name="proposals")
    op.drop_index("uq_proposals_source_proposal_id", table_name="proposals")
    op.drop_index("uq_proposals_active_owner", table_name="proposals")
    op.create_index(
        "uq_proposals_active_owner",
        "proposals",
        ["owner_user_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('pending_approval', 'executing')"),
    )
    op.drop_constraint("ck_proposals_origin", "proposals", type_="check")
    op.drop_column("proposals", "source_proposal_id")
    op.drop_column("proposals", "request_reason")
    op.drop_column("proposals", "requested_by_name")
    op.drop_column("proposals", "requested_by_user_id")
    op.drop_column("proposals", "origin")
