"""Add nullable `edit_meta` JSONB column on `proposal_revisions`.

Revision ID: 0007_proposal_edit_meta
Revises: 0006_v3_scheduler_notifications
Create Date: 2027-01-01
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_proposal_edit_meta"
down_revision: str | None = "0006_v3_scheduler_notifications"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "proposal_revisions",
        sa.Column("edit_meta", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("proposal_revisions", "edit_meta")
