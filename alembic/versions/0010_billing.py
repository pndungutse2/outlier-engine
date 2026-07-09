"""add Stripe billing columns to subscribers (explainer paywall)

Revision ID: 0010
Revises: 0009
Create Date: 2026-07-09
"""

import sqlalchemy as sa

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "subscribers",
        sa.Column("plan", sa.String(20), nullable=False, server_default="free"),
    )
    op.add_column(
        "subscribers",
        sa.Column("stripe_customer_id", sa.String(255), nullable=True),
    )  # uniqueness enforced by the index below, not here
    op.add_column(
        "subscribers",
        sa.Column("stripe_subscription_id", sa.String(255), nullable=True),
    )
    op.add_column(
        "subscribers",
        sa.Column("plan_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_subscribers_stripe_customer_id", "subscribers", ["stripe_customer_id"], unique=True
    )

    op.create_table(
        "subscriber_unlocks",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "subscriber_id", sa.BigInteger, sa.ForeignKey("subscribers.id"), nullable=False
        ),
        sa.Column("video_id", sa.String(16), sa.ForeignKey("videos.id"), nullable=False),
        sa.Column("unlocked_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index(
        "ix_subscriber_unlocks_sub_video",
        "subscriber_unlocks",
        ["subscriber_id", "video_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_subscriber_unlocks_sub_video", table_name="subscriber_unlocks")
    op.drop_table("subscriber_unlocks")

    op.drop_index("ix_subscribers_stripe_customer_id", table_name="subscribers")
    op.drop_column("subscribers", "plan_updated_at")
    op.drop_column("subscribers", "stripe_subscription_id")
    op.drop_column("subscribers", "stripe_customer_id")
    op.drop_column("subscribers", "plan")
