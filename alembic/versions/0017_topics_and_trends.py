"""add topics + topic_trends tables (roadmap M3/M4)

Revision ID: 0017
Revises: 0016
Create Date: 2026-07-13
"""

import sqlalchemy as sa

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "topics",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("term", sa.String(200), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_topics_term", "topics", ["term"], unique=True)

    op.create_table(
        "topic_trends",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("topic_id", sa.BigInteger, sa.ForeignKey("topics.id"), nullable=False),
        sa.Column("niche", sa.String(50), nullable=False),
        sa.Column("method", sa.String(30), nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("video_count", sa.Integer, nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_topic_trends_topic_id", "topic_trends", ["topic_id"])
    op.create_index("ix_topic_trends_niche", "topic_trends", ["niche"])
    op.create_index(
        "ix_topic_trends_lookup",
        "topic_trends",
        ["topic_id", "niche", "method", "period_start"],
        unique=True,
    )
    op.create_index(
        "ix_topic_trends_niche_period", "topic_trends", ["niche", "method", "period_start"]
    )


def downgrade() -> None:
    op.drop_index("ix_topic_trends_niche_period", table_name="topic_trends")
    op.drop_index("ix_topic_trends_lookup", table_name="topic_trends")
    op.drop_index("ix_topic_trends_niche", table_name="topic_trends")
    op.drop_index("ix_topic_trends_topic_id", table_name="topic_trends")
    op.drop_table("topic_trends")
    op.drop_index("ix_topics_term", table_name="topics")
    op.drop_table("topics")
