"""add video_topics table (roadmap M5)

Revision ID: 0018
Revises: 0017
Create Date: 2026-07-13
"""

import sqlalchemy as sa

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "video_topics",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("video_id", sa.String(16), sa.ForeignKey("videos.id"), nullable=False),
        sa.Column("topic_id", sa.BigInteger, sa.ForeignKey("topics.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_video_topics_video_id", "video_topics", ["video_id"])
    op.create_index("ix_video_topics_topic_id", "video_topics", ["topic_id"])
    op.create_index(
        "ix_video_topics_lookup", "video_topics", ["video_id", "topic_id"], unique=True
    )


def downgrade() -> None:
    op.drop_index("ix_video_topics_lookup", table_name="video_topics")
    op.drop_index("ix_video_topics_topic_id", table_name="video_topics")
    op.drop_index("ix_video_topics_video_id", table_name="video_topics")
    op.drop_table("video_topics")
