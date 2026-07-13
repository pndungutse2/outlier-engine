"""add videos.description and videos.tags (roadmap M1)

Revision ID: 0015
Revises: 0014
Create Date: 2026-07-13
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("videos", sa.Column("description", sa.Text(), nullable=True))
    op.add_column(
        "videos",
        sa.Column(
            "tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default="[]"
        ),
    )


def downgrade() -> None:
    op.drop_column("videos", "tags")
    op.drop_column("videos", "description")
