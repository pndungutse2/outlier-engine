"""add watchlist_entries table (paid per-user channel watchlist)

Revision ID: 0023
Revises: 0022
Create Date: 2026-07-14
"""

import sqlalchemy as sa

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "watchlist_entries",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("subscriber_id", sa.BigInteger, sa.ForeignKey("subscribers.id"), nullable=False),
        sa.Column("channel_id", sa.String(32), sa.ForeignKey("channels.id"), nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_watchlist_entries_subscriber_id", "watchlist_entries", ["subscriber_id"])
    op.create_index("ix_watchlist_entries_channel_id", "watchlist_entries", ["channel_id"])
    op.create_index(
        "ix_watchlist_entries_sub_channel",
        "watchlist_entries",
        ["subscriber_id", "channel_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_watchlist_entries_sub_channel", table_name="watchlist_entries")
    op.drop_index("ix_watchlist_entries_channel_id", table_name="watchlist_entries")
    op.drop_index("ix_watchlist_entries_subscriber_id", table_name="watchlist_entries")
    op.drop_table("watchlist_entries")
