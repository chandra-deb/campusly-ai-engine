"""Add V3 Slice 1 scheduler DM notification run kind (`personal_dm_notification`).

Revision ID: 0006_v3_scheduler_notifications
Revises: 0005_v3_m2_command_center
Create Date: 2026-12-27
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006_v3_scheduler_notifications"
down_revision: str | None = "0005_v3_m2_command_center"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_runs_target_scope", "runs", type_="check")
    op.drop_constraint("ck_runs_kind", "runs", type_="check")
    op.create_check_constraint(
        "ck_runs_kind",
        "runs",
        "kind IN ('question', 'leader_statement', 'activity_recheck', "
        "'personal_dm_turn', 'personal_dm_confirmation', 'personal_dm_inbound_card', "
        "'personal_dm_notification')",
    )
    op.create_check_constraint(
        "ck_runs_target_scope",
        "runs",
        "(kind IN ('question', 'leader_statement', 'activity_recheck') "
        "AND group_id IS NOT NULL AND personal_dm_user_id IS NULL) "
        "OR (kind IN ('personal_dm_turn', 'personal_dm_confirmation', "
        "'personal_dm_inbound_card', 'personal_dm_notification') "
        "AND personal_dm_user_id IS NOT NULL AND group_id IS NULL)",
    )


def downgrade() -> None:
    # Non-destructive downgrade: refuse safely if any personal_dm_notification runs exist.
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM runs WHERE kind = 'personal_dm_notification'
            ) THEN
                RAISE EXCEPTION 'Cannot downgrade 0006 while personal_dm_notification runs exist';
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
