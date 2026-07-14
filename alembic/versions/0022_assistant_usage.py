"""add assistant_usage table (roadmap: assistant credit system)

Revision ID: 0022
Revises: 0021
Create Date: 2026-07-14
"""

import sqlalchemy as sa

from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "assistant_usage",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("subscriber_id", sa.BigInteger, sa.ForeignKey("subscribers.id"), nullable=False),
        sa.Column("model", sa.String(50), nullable=False),
        sa.Column("prompt_tokens", sa.Integer, nullable=False),
        sa.Column("completion_tokens", sa.Integer, nullable=False),
        sa.Column("cost_usd", sa.Float, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_assistant_usage_subscriber_id", "assistant_usage", ["subscriber_id"])
    op.create_index(
        "ix_assistant_usage_sub_time", "assistant_usage", ["subscriber_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_assistant_usage_sub_time", table_name="assistant_usage")
    op.drop_index("ix_assistant_usage_subscriber_id", table_name="assistant_usage")
    op.drop_table("assistant_usage")
