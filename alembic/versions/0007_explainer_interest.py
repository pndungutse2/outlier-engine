"""add explainer_interest (demand signal for the future outlier explainer)

Revision ID: 0007
Revises: 0006
Create Date: 2026-07-09
"""

import sqlalchemy as sa

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "explainer_interest",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("video_id", sa.String(16), sa.ForeignKey("videos.id"), nullable=False),
        sa.Column("subscriber_id", sa.BigInteger, sa.ForeignKey("subscribers.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_explainer_interest_video_id", "explainer_interest", ["video_id"])
    op.create_index("ix_explainer_interest_subscriber_id", "explainer_interest", ["subscriber_id"])


def downgrade() -> None:
    op.drop_index("ix_explainer_interest_subscriber_id", table_name="explainer_interest")
    op.drop_index("ix_explainer_interest_video_id", table_name="explainer_interest")
    op.drop_table("explainer_interest")
