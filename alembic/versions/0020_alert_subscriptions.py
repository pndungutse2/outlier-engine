"""add alert_subscriptions table + alerts AppSettings columns (roadmap Reporting)

Revision ID: 0020
Revises: 0019
Create Date: 2026-07-13
"""

import sqlalchemy as sa

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "alert_subscriptions",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("subscriber_id", sa.BigInteger, sa.ForeignKey("subscribers.id"), nullable=False),
        sa.Column("niche", sa.String(50), nullable=False),
        sa.Column("method", sa.String(30), nullable=False, server_default="velocity_v1"),
        sa.Column("min_score", sa.Float, nullable=False, server_default="5.0"),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_alert_subscriptions_subscriber_id", "alert_subscriptions", ["subscriber_id"]
    )
    op.create_index("ix_alert_subscriptions_niche", "alert_subscriptions", ["niche"])
    op.create_index(
        "ix_alert_subscriptions_lookup",
        "alert_subscriptions",
        ["subscriber_id", "niche", "method"],
        unique=True,
    )

    op.add_column(
        "app_settings",
        sa.Column("alerts_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column("app_settings", sa.Column("last_alerts_checked_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("app_settings", "last_alerts_checked_at")
    op.drop_column("app_settings", "alerts_enabled")
    op.drop_index("ix_alert_subscriptions_lookup", table_name="alert_subscriptions")
    op.drop_index("ix_alert_subscriptions_niche", table_name="alert_subscriptions")
    op.drop_index("ix_alert_subscriptions_subscriber_id", table_name="alert_subscriptions")
    op.drop_table("alert_subscriptions")
