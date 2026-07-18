"""add composite index on outlier_scores(video_id, method, scored_at)

Revision ID: 0027
Revises: 0026
Create Date: 2026-07-19

Every "latest score per video" query in app/api.py (dashboard, /outliers,
video trend, channel videos) ranks OutlierScore rows with
row_number() over (partition by video_id, method order by scored_at desc).
outlier_scores is append-only (a new row every scoring run, never updated
in place) and had no index matching that partition/order shape — so
Postgres had to sort the whole table on every request. Measured in
production: /api/dashboard was taking 9-14s regardless of niche filter
(confirming the cost was in the ranking, not in how much got returned),
with /outliers — a much simpler query — still taking ~1.75s. This index
is exactly the shape the window function needs.

CONCURRENTLY so this doesn't lock outlier_scores against the scheduler's
writes while the index builds on a live table; can't run inside a
transaction, hence the autocommit block.
"""

import sqlalchemy as sa

from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_outlier_scores_video_method_scored_at"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            INDEX_NAME,
            "outlier_scores",
            ["video_id", "method", sa.text("scored_at DESC")],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(INDEX_NAME, table_name="outlier_scores", postgresql_concurrently=True)
