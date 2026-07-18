"""add push_subscriptions table (web push for standing alerts)

Revision ID: 0026
Revises: 0025
Create Date: 2026-07-18
"""

import sqlalchemy as sa

from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "push_subscriptions",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("subscriber_id", sa.BigInteger, sa.ForeignKey("subscribers.id"), nullable=False),
        sa.Column("endpoint", sa.Text, nullable=False, unique=True),
        sa.Column("p256dh", sa.String(255), nullable=False),
        sa.Column("auth", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_push_subscriptions_subscriber_id", "push_subscriptions", ["subscriber_id"])


def downgrade() -> None:
    op.drop_index("ix_push_subscriptions_subscriber_id", table_name="push_subscriptions")
    op.drop_table("push_subscriptions")
