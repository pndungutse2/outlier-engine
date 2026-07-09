"""add explanation backfill AppSettings columns

Revision ID: 0011
Revises: 0010
Create Date: 2026-07-09
"""

import sqlalchemy as sa

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "app_settings",
        sa.Column("explanation_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "app_settings",
        sa.Column("explanation_max_per_run", sa.Integer, nullable=False, server_default="20"),
    )
    op.add_column(
        "app_settings",
        sa.Column("last_explanation_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("app_settings", "last_explanation_at")
    op.drop_column("app_settings", "explanation_max_per_run")
    op.drop_column("app_settings", "explanation_enabled")
