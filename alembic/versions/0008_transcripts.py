"""add transcripts table + transcription AppSettings columns

Revision ID: 0008
Revises: 0007
Create Date: 2026-07-09
"""

import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "transcripts",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "video_id", sa.String(16), sa.ForeignKey("videos.id"), nullable=False, unique=True
        ),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("source", sa.String(30), nullable=True),
        sa.Column("language", sa.String(10), nullable=True),
        sa.Column("text", sa.Text, nullable=True),
        sa.Column("error", sa.String(255), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_transcripts_video_id", "transcripts", ["video_id"], unique=True)

    op.add_column(
        "app_settings",
        sa.Column("transcription_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "app_settings",
        sa.Column("transcription_max_per_run", sa.Integer, nullable=False, server_default="5"),
    )
    op.add_column(
        "app_settings",
        sa.Column("last_transcription_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("app_settings", "last_transcription_at")
    op.drop_column("app_settings", "transcription_max_per_run")
    op.drop_column("app_settings", "transcription_enabled")

    op.drop_index("ix_transcripts_video_id", table_name="transcripts")
    op.drop_table("transcripts")
