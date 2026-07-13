"""add subscribers.welcomed_at (roadmap: onboarding + account deletion)

Revision ID: 0021
Revises: 0020
Create Date: 2026-07-13
"""

import sqlalchemy as sa

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("subscribers", sa.Column("welcomed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("subscribers", "welcomed_at")
