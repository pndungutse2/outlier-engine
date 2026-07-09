"""add explanations table (LLM "why is this breaking out" cache)

Revision ID: 0009
Revises: 0008
Create Date: 2026-07-09
"""

import sqlalchemy as sa

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "explanations",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column(
            "video_id", sa.String(16), sa.ForeignKey("videos.id"), nullable=False, unique=True
        ),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("model", sa.String(50), nullable=True),
        sa.Column("text", sa.Text, nullable=True),
        sa.Column("error", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_explanations_video_id", "explanations", ["video_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_explanations_video_id", table_name="explanations")
    op.drop_table("explanations")
