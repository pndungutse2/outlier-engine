"""add niche_mood_insights table (weekly-cached LLM mood judgment for /state pages)

Revision ID: 0014
Revises: 0013
Create Date: 2026-07-10
"""

import sqlalchemy as sa

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "niche_mood_insights",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("niche", sa.String(50), nullable=False),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("mood_text", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index(
        "ix_niche_mood_insights_niche", "niche_mood_insights", ["niche"]
    )
    op.create_index(
        "ix_niche_mood_insights_niche_period",
        "niche_mood_insights",
        ["niche", "period_start"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_niche_mood_insights_niche_period", table_name="niche_mood_insights")
    op.drop_index("ix_niche_mood_insights_niche", table_name="niche_mood_insights")
    op.drop_table("niche_mood_insights")
