"""initial schema: channels, videos, snapshots, baselines, scores

Revision ID: 0001
Revises:
Create Date: 2026-07-08
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channels",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("handle", sa.String(100)),
        sa.Column("niche", sa.String(50), nullable=False, index=True),
        sa.Column("uploads_playlist_id", sa.String(34)),
        sa.Column("subscriber_count", sa.BigInteger),
        sa.Column("video_count", sa.Integer),
        sa.Column(
            "first_seen_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column("last_refreshed_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "videos",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column(
            "channel_id", sa.String(32), sa.ForeignKey("channels.id"),
            nullable=False, index=True,
        ),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("duration_seconds", sa.Integer),
        sa.Column("is_short", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column(
            "first_seen_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
    )
    op.create_table(
        "stat_snapshots",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("video_id", sa.String(16), sa.ForeignKey("videos.id"), nullable=False),
        sa.Column(
            "captured_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column("view_count", sa.BigInteger, nullable=False),
        sa.Column("like_count", sa.BigInteger),
        sa.Column("comment_count", sa.BigInteger),
    )
    op.create_index("ix_snapshots_video_time", "stat_snapshots", ["video_id", "captured_at"])
    op.create_table(
        "channel_baselines",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "channel_id", sa.String(32), sa.ForeignKey("channels.id"),
            nullable=False, index=True,
        ),
        sa.Column(
            "computed_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column("is_short", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("median_views", sa.Float, nullable=False),
        sa.Column("mad_views", sa.Float, nullable=False),
        sa.Column("sample_size", sa.Integer, nullable=False),
        sa.Column("window_params", JSONB, nullable=False, server_default="{}"),
    )
    op.create_table(
        "outlier_scores",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "video_id", sa.String(16), sa.ForeignKey("videos.id"),
            nullable=False, index=True,
        ),
        sa.Column(
            "baseline_id", sa.BigInteger, sa.ForeignKey("channel_baselines.id"),
            nullable=False,
        ),
        sa.Column(
            "scored_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column("score", sa.Float, nullable=False),
        sa.Column("is_outlier", sa.Boolean, nullable=False, index=True),
        sa.Column("method", sa.String(30), nullable=False, server_default="median_ratio_v1"),
    )


def downgrade() -> None:
    op.drop_table("outlier_scores")
    op.drop_table("channel_baselines")
    op.drop_index("ix_snapshots_video_time", table_name="stat_snapshots")
    op.drop_table("stat_snapshots")
    op.drop_table("videos")
    op.drop_table("channels")
