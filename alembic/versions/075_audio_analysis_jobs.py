"""Audio analysis jobs, the analyzer of an analysis, and the analysis a user chose.

Revision ID: 075
Revises: 074

* ``audio_analysis_jobs``: one row per request to analyze a library audio asset, a queue row until
  an analyzer takes it. Generic over its asset (exactly one of ``upload_id`` / ``output_id``) and
  its kind; the studio audio version is only provenance (``SET NULL``). At most one queued or
  running job per asset and kind.
* ``library_audio_analyses.analyzer``: what produced an ``apex`` analysis, set exactly for
  ``apex``. No ``apex`` row exists before this revision; the upgrade refuses to run if one does,
  rather than invent an analyzer for it.
* ``studio_track_audio.analysis_source``: the analysis the user chose for that audio (``NULL`` is
  automatic).

The check lists are literals on purpose: this migration does not move when the enums do.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "075"
down_revision: str | Sequence[str] | None = "074"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)

JOB_KINDS = ("musical",)
JOB_STATUSES = ("queued", "running", "succeeded", "failed")
JOB_ERROR_CODES = (
    "input_missing",
    "decode_failed",
    "audio_too_long",
    "no_beats_found",
    "timeout",
    "analysis_failed",
    "attempts_exhausted",
    "analyzer_unavailable",
)
ANALYSIS_SOURCES = ("suno", "apex")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    rendered = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({rendered})"


def upgrade() -> None:
    existing = op.get_bind().execute(
        sa.text("SELECT count(*) FROM library_audio_analyses WHERE source = 'apex'")
    )
    if existing.scalar_one():
        raise RuntimeError(
            "library_audio_analyses already holds 'apex' rows, which cannot be given an analyzer: "
            "delete them (they are a cache) or name their analyzer, then upgrade again"
        )
    op.add_column("library_audio_analyses", sa.Column("analyzer", sa.String(64), nullable=True))
    op.create_check_constraint(
        "ck_library_audio_analyses_analyzer",
        "library_audio_analyses",
        "(source = 'apex') = (analyzer IS NOT NULL)",
    )

    op.add_column("studio_track_audio", sa.Column("analysis_source", sa.String(10), nullable=True))
    op.create_check_constraint(
        "ck_studio_track_audio_analysis_source",
        "studio_track_audio",
        _in_list("analysis_source", ANALYSIS_SOURCES),
    )

    op.create_table(
        "audio_analysis_jobs",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("audio_version_id", _UUID, nullable=True),
        sa.Column("upload_id", _UUID, nullable=True),
        sa.Column("output_id", _UUID, nullable=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("error_code", sa.String(32), nullable=True),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("lease_token", _UUID, nullable=True),
        sa.Column("lease_expires_at", _TS, nullable=True),
        sa.Column("analysis_id", _UUID, nullable=True),
        sa.Column("analyzer", sa.String(64), nullable=True),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("started_at", _TS, nullable=True),
        sa.Column("finished_at", _TS, nullable=True),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["audio_version_id"],
            ["studio_track_audio.id"],
            name="fk_audio_analysis_jobs_audio",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(["upload_id"], ["user_images.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["output_id"], ["generation_outputs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["library_audio_analyses.id"],
            name="fk_audio_analysis_jobs_analysis",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint(
            "num_nonnulls(upload_id, output_id) = 1", name="ck_audio_analysis_jobs_one_asset"
        ),
        sa.CheckConstraint(_in_list("kind", JOB_KINDS), name="ck_audio_analysis_jobs_kind"),
        sa.CheckConstraint("duration_ms > 0", name="ck_audio_analysis_jobs_duration"),
        sa.CheckConstraint(_in_list("status", JOB_STATUSES), name="ck_audio_analysis_jobs_status"),
        sa.CheckConstraint(
            f"error_code IS NULL OR {_in_list('error_code', JOB_ERROR_CODES)}",
            name="ck_audio_analysis_jobs_error_code_value",
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)",
            name="ck_audio_analysis_jobs_error_code",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_audio_analysis_jobs_attempts"),
        sa.CheckConstraint(
            "(status = 'running') = (lease_token IS NOT NULL)", name="ck_audio_analysis_jobs_lease"
        ),
        sa.CheckConstraint(
            "(lease_token IS NULL) = (lease_expires_at IS NULL)",
            name="ck_audio_analysis_jobs_lease_pair",
        ),
    )
    op.create_index("ix_audio_analysis_jobs_product_id", "audio_analysis_jobs", ["product_id"])
    op.create_index(
        "uq_audio_analysis_jobs_active_upload",
        "audio_analysis_jobs",
        ["upload_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index(
        "uq_audio_analysis_jobs_active_output",
        "audio_analysis_jobs",
        ["output_id", "kind"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index(
        "ix_audio_analysis_jobs_status_created", "audio_analysis_jobs", ["status", "created_at"]
    )
    op.create_index(
        "ix_audio_analysis_jobs_user_created", "audio_analysis_jobs", ["user_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("audio_analysis_jobs")
    op.drop_constraint("ck_studio_track_audio_analysis_source", "studio_track_audio", type_="check")
    op.drop_column("studio_track_audio", "analysis_source")
    op.drop_constraint(
        "ck_library_audio_analyses_analyzer", "library_audio_analyses", type_="check"
    )
    op.drop_column("library_audio_analyses", "analyzer")
