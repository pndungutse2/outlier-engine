"""add niches + app_settings tables for DB-driven config

Backfills niches from the distinct values already in channels.niche, and
bootstraps a single app_settings row matching the current env-based scheduler
behavior (enabled, 6h interval) so this doesn't change anything on deploy —
discovery starts disabled until configured from /settings.

Revision ID: 0003
Revises: 0002
Create Date: 2026-07-08
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "niches",
        sa.Column("slug", sa.String(50), primary_key=True),
        sa.Column("discovery_keywords", JSONB, nullable=False, server_default="[]"),
        sa.Column("min_subscribers", sa.Integer, nullable=True),
        sa.Column("min_videos", sa.Integer, nullable=True),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("last_discovered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "app_settings",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("scheduler_enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("refresh_interval_hours", sa.Integer, nullable=False, server_default="6"),
        sa.Column("discovery_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("discovery_interval_days", sa.Integer, nullable=False, server_default="7"),
        sa.Column("discovery_min_subscribers", sa.Integer, nullable=False, server_default="10000"),
        sa.Column("discovery_min_videos", sa.Integer, nullable=False, server_default="10"),
        sa.Column("discovery_max_new_per_niche", sa.Integer, nullable=False, server_default="5"),
        sa.Column("discovery_queries_per_niche", sa.Integer, nullable=False, server_default="2"),
        sa.Column("last_refresh_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_discovery_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.execute("INSERT INTO app_settings (id) VALUES (1)")
    op.execute(
        "INSERT INTO niches (slug) SELECT DISTINCT niche FROM channels "
        "ON CONFLICT (slug) DO NOTHING"
    )


def downgrade() -> None:
    op.drop_table("app_settings")
    op.drop_table("niches")
