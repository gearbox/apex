"""Studio shot takes and picks (S4b): video takes rendered from storyboard shots.

Revision ID: 067
Revises: 066

* ``generation_jobs.hidden_from_library``: a generic flag; the library listing leaves the outputs
  of such a job out (the studio hides the takes it renders).
* ``studio_shot_takes``: one Wan generation built from a storyboard shot, owned by an audio version
  and a shot id, with the fingerprint of what it was rendered from. A queue row until the
  submitter worker sends it; the job's own status is read through the join afterwards.
* ``studio_shot_picks``: the take chosen for a shot; holds the take's file through the library's
  hold. The take key is NO ACTION, so a picked take cannot be deleted.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "067"
down_revision: str | Sequence[str] | None = "066"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)

_AUDIO_OWNER_COLUMNS = [
    "studio_track_audio.id",
    "studio_track_audio.user_id",
    "studio_track_audio.product_id",
]


def upgrade() -> None:
    op.add_column(
        "generation_jobs",
        sa.Column(
            "hidden_from_library", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )

    # The target of the takes' and picks' composite owner foreign keys.
    op.create_unique_constraint(
        "uq_studio_track_audio_id_owner",
        "studio_track_audio",
        ["id", "user_id", "product_id"],
    )

    op.create_table(
        "studio_shot_takes",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("audio_version_id", _UUID, nullable=False),
        sa.Column("shot_id", _UUID, nullable=False),
        sa.Column("storyboard_id", _UUID, nullable=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("job_id", _UUID, nullable=True),
        sa.Column("error_code", sa.String(60), nullable=True),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("prompt_source", sa.String(10), nullable=False),
        sa.Column(
            "reference_ids",
            postgresql.ARRAY(_UUID),
            nullable=False,
            server_default=sa.text("'{}'::uuid[]"),
        ),
        sa.Column("reference_count", sa.SmallInteger(), nullable=False),
        sa.Column("duration_s", sa.SmallInteger(), nullable=False),
        sa.Column("resolution", sa.String(8), nullable=False),
        sa.Column("aspect_ratio", sa.String(8), nullable=False),
        sa.Column("quoted_tokens", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_attempt_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("lease_expires_at", _TS, nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["audio_version_id", "user_id", "product_id"],
            _AUDIO_OWNER_COLUMNS,
            name="fk_studio_shot_takes_audio_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["storyboard_id"],
            ["studio_storyboards.id"],
            name="fk_studio_shot_takes_storyboard",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["generation_jobs.id"],
            name="fk_studio_shot_takes_job",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "user_id", "idempotency_key", "shot_id", name="uq_studio_shot_takes_idempotency"
        ),
        sa.UniqueConstraint(
            "id", "audio_version_id", "shot_id", name="uq_studio_shot_takes_id_audio_shot"
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'submitted', 'failed')", name="ck_studio_shot_takes_status"
        ),
        sa.CheckConstraint("mode IN ('r2v', 't2v')", name="ck_studio_shot_takes_mode"),
        sa.CheckConstraint(
            "prompt_source IN ('template', 'edited', 'ai')",
            name="ck_studio_shot_takes_prompt_source",
        ),
        sa.CheckConstraint(
            "error_code IS NULL OR error_code IN ('insufficient_tokens', 'model_not_allowed', "
            "'reference_missing', 'submit_timeout', 'invalid_request', 'internal_error')",
            name="ck_studio_shot_takes_error_code_value",
        ),
        sa.CheckConstraint(
            "char_length(prompt) BETWEEN 1 AND 4096", name="ck_studio_shot_takes_prompt_length"
        ),
        sa.CheckConstraint(
            "reference_count BETWEEN 0 AND 8", name="ck_studio_shot_takes_reference_count"
        ),
        sa.CheckConstraint(
            "cardinality(reference_ids) = reference_count",
            name="ck_studio_shot_takes_reference_ids",
        ),
        sa.CheckConstraint("duration_s > 0", name="ck_studio_shot_takes_duration"),
        sa.CheckConstraint("quoted_tokens >= 0", name="ck_studio_shot_takes_quoted_tokens"),
        sa.CheckConstraint("attempts >= 0", name="ck_studio_shot_takes_attempts"),
        sa.CheckConstraint(
            "(mode = 't2v') = (reference_count = 0)", name="ck_studio_shot_takes_mode_refs"
        ),
        sa.CheckConstraint(
            "status NOT IN ('queued', 'failed') OR job_id IS NULL",
            name="ck_studio_shot_takes_job_by_status",
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)", name="ck_studio_shot_takes_error_code"
        ),
    )
    op.create_index("ix_studio_shot_takes_product_id", "studio_shot_takes", ["product_id"])
    op.create_index("ix_studio_shot_takes_user_id", "studio_shot_takes", ["user_id"])
    op.create_index(
        "ix_studio_shot_takes_due",
        "studio_shot_takes",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_studio_shot_takes_active_owner",
        "studio_shot_takes",
        ["user_id", "product_id"],
        postgresql_where=sa.text("status IN ('queued', 'submitted')"),
    )
    op.create_index(
        "ix_studio_shot_takes_shot",
        "studio_shot_takes",
        ["audio_version_id", "shot_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "uq_studio_shot_takes_job",
        "studio_shot_takes",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text("job_id IS NOT NULL"),
    )
    op.create_index(
        "ix_studio_shot_takes_storyboard",
        "studio_shot_takes",
        ["storyboard_id"],
        postgresql_where=sa.text("storyboard_id IS NOT NULL"),
    )

    op.create_table(
        "studio_shot_picks",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("audio_version_id", _UUID, nullable=False),
        sa.Column("shot_id", _UUID, nullable=False),
        sa.Column("take_id", _UUID, nullable=False),
        sa.Column("hold_id", _UUID, nullable=False),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["audio_version_id", "user_id", "product_id"],
            _AUDIO_OWNER_COLUMNS,
            name="fk_studio_shot_picks_audio_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["take_id", "audio_version_id", "shot_id"],
            [
                "studio_shot_takes.id",
                "studio_shot_takes.audio_version_id",
                "studio_shot_takes.shot_id",
            ],
            name="fk_studio_shot_picks_take",
            ondelete="NO ACTION",
        ),
        sa.ForeignKeyConstraint(
            ["hold_id"],
            ["library_asset_holds.id"],
            name="fk_studio_shot_picks_hold",
            ondelete="NO ACTION",
        ),
        sa.UniqueConstraint("hold_id"),
        sa.UniqueConstraint("audio_version_id", "shot_id", name="uq_studio_shot_picks_shot"),
    )
    op.create_index("ix_studio_shot_picks_product_id", "studio_shot_picks", ["product_id"])
    op.create_index("ix_studio_shot_picks_user_id", "studio_shot_picks", ["user_id"])
    op.create_index("ix_studio_shot_picks_take", "studio_shot_picks", ["take_id"])


def downgrade() -> None:
    # Hold the tables through the check and the drop so a concurrent write cannot slip in.
    op.execute("LOCK TABLE studio_shot_takes, studio_shot_picks IN ACCESS EXCLUSIVE MODE")
    # This also works in Alembic's offline SQL mode.
    op.execute(
        sa.text("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM studio_shot_takes)
                OR EXISTS (SELECT 1 FROM studio_shot_picks)
            THEN
                RAISE EXCEPTION 'Cannot downgrade 067 while shot takes or picks exist';
            END IF;
        END $$;
        """)
    )
    op.drop_table("studio_shot_picks")
    op.drop_table("studio_shot_takes")
    op.drop_constraint("uq_studio_track_audio_id_owner", "studio_track_audio", type_="unique")
    op.drop_column("generation_jobs", "hidden_from_library")
