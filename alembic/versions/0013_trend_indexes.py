"""composite indexes for score/baseline trend queries

Revision ID: 0013
Revises: 0012
Create Date: 2026-07-10
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Every scoring query filters/sorts by exactly these columns together —
    # the momentum feature (app/api.py's ranked-scores window function) and
    # the new per-video trend history both hit this shape. video_id/
    # channel_id alone were already indexed but not the composite.
    op.create_index(
        "ix_outlier_scores_video_method_scored",
        "outlier_scores",
        ["video_id", "method", "scored_at"],
    )
    op.create_index(
        "ix_channel_baselines_channel_metric_short_computed",
        "channel_baselines",
        ["channel_id", "metric", "is_short", "computed_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_channel_baselines_channel_metric_short_computed", table_name="channel_baselines"
    )
    op.drop_index("ix_outlier_scores_video_method_scored", table_name="outlier_scores")
