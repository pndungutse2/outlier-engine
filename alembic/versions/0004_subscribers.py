"""add subscribers table (newsletter lead capture)

Revision ID: 0004
Revises: 0003
Create Date: 2026-07-09
"""

import sqlalchemy as sa

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "subscribers",
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("name", sa.String(200), nullable=True),
        sa.Column("niche", sa.String(50), nullable=True),
        sa.Column("source", sa.String(50), nullable=False, server_default="dashboard"),
        sa.Column("unsubscribe_token", sa.String(43), nullable=False),
        sa.Column("subscribed_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("unsubscribed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_subscribers_email", "subscribers", ["email"], unique=True)
    op.create_index(
        "ix_subscribers_unsubscribe_token", "subscribers", ["unsubscribe_token"], unique=True
    )


def downgrade() -> None:
    op.drop_index("ix_subscribers_unsubscribe_token", table_name="subscribers")
    op.drop_index("ix_subscribers_email", table_name="subscribers")
    op.drop_table("subscribers")
