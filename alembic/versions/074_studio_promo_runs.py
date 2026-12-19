"""Studio promo runs.

Revision ID: 074
Revises: 073

* ``studio_runs.kind`` accepts ``promo`` and gains the nullable ``result_promo`` JSONB result.
* The result checks allow promo's own result and enforce its success/shape rules.
* Promo runs leave the track-wide active index and gain one active promo per track.

The enum/check lists are literals so this historical migration never moves with application code.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "074"
down_revision: str | Sequence[str] | None = "073"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_studio_runs_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_kind",
        "studio_runs",
        "kind IN ('plan', 'lyrics', 'revise_lyrics', 'storyboard', 'shot_prompt', 'promo')",
    )
    op.add_column(
        "studio_runs",
        sa.Column("result_promo", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    op.drop_constraint("ck_studio_runs_result_by_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_result_by_kind",
        "studio_runs",
        "(kind = 'plan' OR result_plan_version_id IS NULL)"
        " AND (kind IN ('lyrics', 'revise_lyrics') OR result_lyrics_version_id IS NULL)"
        " AND (kind = 'storyboard' OR result_storyboard_id IS NULL)"
        " AND (kind = 'shot_prompt' OR result_text IS NULL)"
        " AND (kind = 'promo' OR result_promo IS NULL)",
    )
    op.create_check_constraint(
        "ck_studio_runs_promo_result",
        "studio_runs",
        "status <> 'succeeded' OR kind <> 'promo' OR result_promo IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_studio_runs_result_promo_shape",
        "studio_runs",
        "result_promo IS NULL OR jsonb_typeof(result_promo) = 'object'",
    )
    op.drop_index("uq_studio_runs_one_active_per_track", table_name="studio_runs")
    op.create_index(
        "uq_studio_runs_one_active_per_track",
        "studio_runs",
        ["track_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('queued', 'running') AND kind NOT IN ('shot_prompt', 'promo')"
        ),
    )
    op.create_index(
        "uq_studio_runs_one_active_promo",
        "studio_runs",
        ["track_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'promo' AND status IN ('queued', 'running')"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE studio_runs IN ACCESS EXCLUSIVE MODE")
    op.execute(
        sa.text("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM studio_runs WHERE kind = 'promo') THEN
                RAISE EXCEPTION 'Cannot downgrade 074 while promo runs exist';
            END IF;
        END $$;
        """)
    )
    op.drop_index("uq_studio_runs_one_active_promo", table_name="studio_runs")
    op.drop_index("uq_studio_runs_one_active_per_track", table_name="studio_runs")
    op.create_index(
        "uq_studio_runs_one_active_per_track",
        "studio_runs",
        ["track_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running') AND kind <> 'shot_prompt'"),
    )
    op.drop_constraint("ck_studio_runs_result_promo_shape", "studio_runs", type_="check")
    op.drop_constraint("ck_studio_runs_promo_result", "studio_runs", type_="check")
    op.drop_constraint("ck_studio_runs_result_by_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_result_by_kind",
        "studio_runs",
        "(kind = 'plan' OR result_plan_version_id IS NULL)"
        " AND (kind IN ('lyrics', 'revise_lyrics') OR result_lyrics_version_id IS NULL)"
        " AND (kind = 'storyboard' OR result_storyboard_id IS NULL)"
        " AND (kind = 'shot_prompt' OR result_text IS NULL)",
    )
    op.drop_column("studio_runs", "result_promo")
    op.drop_constraint("ck_studio_runs_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_kind",
        "studio_runs",
        "kind IN ('plan', 'lyrics', 'revise_lyrics', 'storyboard', 'shot_prompt')",
    )
