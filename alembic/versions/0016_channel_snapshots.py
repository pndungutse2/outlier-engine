"""add channel_snapshots table (roadmap M2 — subscriber/video count history)

Revision ID: 0016
Revises: 0015
Create Date: 2026-07-13
"""

import sqlalchemy as sa

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "channel_snapshots",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("channel_id", sa.String(32), sa.ForeignKey("channels.id"), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("subscriber_count", sa.BigInteger, nullable=True),
        sa.Column("video_count", sa.Integer, nullable=True),
    )
    op.create_index("ix_channel_snapshots_channel_id", "channel_snapshots", ["channel_id"])
    op.create_index(
        "ix_channel_snapshots_channel_time", "channel_snapshots", ["channel_id", "captured_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_channel_snapshots_channel_time", table_name="channel_snapshots")
    op.drop_index("ix_channel_snapshots_channel_id", table_name="channel_snapshots")
    op.drop_table("channel_snapshots")
