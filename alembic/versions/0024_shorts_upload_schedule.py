"""add shorts_upload_enabled/interval/last_shorts_upload_at to app_settings

Revision ID: 0024
Revises: 0023
Create Date: 2026-07-14
"""

import sqlalchemy as sa

from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "app_settings",
        sa.Column("shorts_upload_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "app_settings",
        sa.Column("shorts_upload_interval_days", sa.Integer, nullable=False, server_default="1"),
    )
    op.add_column("app_settings", sa.Column("last_shorts_upload_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("app_settings", "last_shorts_upload_at")
    op.drop_column("app_settings", "shorts_upload_interval_days")
    op.drop_column("app_settings", "shorts_upload_enabled")
