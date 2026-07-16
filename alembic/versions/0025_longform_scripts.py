"""add longform_scripts table (operator-editable script override)

Revision ID: 0025
Revises: 0024
Create Date: 2026-07-16
"""

import sqlalchemy as sa

from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "longform_scripts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("yaml_text", sa.Text, nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("longform_scripts")
