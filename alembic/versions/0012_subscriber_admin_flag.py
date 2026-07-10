"""add is_admin flag to subscribers (operator paywall bypass for testing)

Revision ID: 0012
Revises: 0011
Create Date: 2026-07-10
"""

import sqlalchemy as sa

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "subscribers",
        sa.Column("is_admin", sa.Boolean, nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("subscribers", "is_admin")
