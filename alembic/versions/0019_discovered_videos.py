"""add discovered_videos table + video-discovery AppSettings columns (roadmap M8)

Revision ID: 0019
Revises: 0018
Create Date: 2026-07-13
"""

import sqlalchemy as sa

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "discovered_videos",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("video_id", sa.String(16), nullable=False),
        sa.Column("channel_id", sa.String(32), nullable=False),
        sa.Column("channel_title", sa.String(200), nullable=False),
        sa.Column("niche", sa.String(50), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("view_count", sa.BigInteger, nullable=False),
        sa.Column("subscriber_count", sa.BigInteger, nullable=False),
        sa.Column("breakout_ratio", sa.Float, nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("discovered_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("dismissed", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.create_index(
        "ix_discovered_videos_video_id", "discovered_videos", ["video_id"], unique=True
    )
    op.create_index("ix_discovered_videos_niche", "discovered_videos", ["niche"])
    op.create_index(
        "ix_discovered_videos_niche_dismissed", "discovered_videos", ["niche", "dismissed"]
    )

    op.add_column(
        "app_settings",
        sa.Column("video_discovery_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "app_settings",
        sa.Column("video_discovery_interval_days", sa.Integer, nullable=False, server_default="7"),
    )
    op.add_column(
        "app_settings",
        sa.Column("video_discovery_max_age_days", sa.Integer, nullable=False, server_default="14"),
    )
    op.add_column(
        "app_settings",
        sa.Column("video_discovery_min_views", sa.Integer, nullable=False, server_default="1000"),
    )
    op.add_column(
        "app_settings",
        sa.Column(
            "video_discovery_breakout_ratio", sa.Float, nullable=False, server_default="2.0"
        ),
    )
    op.add_column(
        "app_settings",
        sa.Column("video_discovery_max_per_niche", sa.Integer, nullable=False, server_default="10"),
    )
    op.add_column(
        "app_settings", sa.Column("last_video_discovery_at", sa.DateTime(timezone=True))
    )
    op.add_column("niches", sa.Column("last_video_discovered_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("niches", "last_video_discovered_at")
    op.drop_column("app_settings", "last_video_discovery_at")
    op.drop_column("app_settings", "video_discovery_max_per_niche")
    op.drop_column("app_settings", "video_discovery_breakout_ratio")
    op.drop_column("app_settings", "video_discovery_min_views")
    op.drop_column("app_settings", "video_discovery_max_age_days")
    op.drop_column("app_settings", "video_discovery_interval_days")
    op.drop_column("app_settings", "video_discovery_enabled")
    op.drop_index("ix_discovered_videos_niche_dismissed", table_name="discovered_videos")
    op.drop_index("ix_discovered_videos_niche", table_name="discovered_videos")
    op.drop_index("ix_discovered_videos_video_id", table_name="discovered_videos")
    op.drop_table("discovered_videos")
