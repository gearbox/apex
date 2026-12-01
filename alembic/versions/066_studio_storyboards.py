"""Library audio analysis, versioned storyboards and director runs.

Revision ID: 066
Revises: 065
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "066"
down_revision: str | Sequence[str] | None = "065"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "library_audio_analyses",
        sa.Column("id", _UUID, primary_key=True),
        sa.Column("upload_id", _UUID, sa.ForeignKey("user_images.id", ondelete="CASCADE")),
        sa.Column("output_id", _UUID, sa.ForeignKey("generation_outputs.id", ondelete="CASCADE")),
        sa.Column("source", sa.String(10), nullable=False),
        sa.Column("bpm", sa.Numeric(6, 2)),
        sa.Column("time_signature", sa.SmallInteger()),
        sa.Column("key", sa.String(40)),
        sa.Column("beats", postgresql.JSONB(), nullable=False),
        sa.Column("sections", postgresql.JSONB(), nullable=False),
        sa.Column("dropped_beats", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("dropped_sections", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("partial", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.CheckConstraint(
            "num_nonnulls(upload_id, output_id) = 1", name="ck_library_audio_analyses_one_asset"
        ),
        sa.CheckConstraint("source IN ('suno', 'apex')", name="ck_library_audio_analyses_source"),
        sa.CheckConstraint("bpm > 0", name="ck_library_audio_analyses_bpm"),
        sa.CheckConstraint(
            "time_signature BETWEEN 1 AND 16", name="ck_library_audio_analyses_time_signature"
        ),
        sa.CheckConstraint(
            "octet_length(beats::text) <= 262144", name="ck_library_audio_analyses_beats_size"
        ),
        sa.CheckConstraint(
            "octet_length(sections::text) <= 262144", name="ck_library_audio_analyses_sections_size"
        ),
    )
    for asset_type in ("upload", "output"):
        column = f"{asset_type}_id"
        op.create_index(
            f"uq_library_audio_analyses_{asset_type}",
            "library_audio_analyses",
            [column, "source"],
            unique=True,
            postgresql_where=sa.text(f"{column} IS NOT NULL"),
        )

    op.create_table(
        "studio_storyboards",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("track_id", _UUID, nullable=False),
        sa.Column("audio_version_id", _UUID, nullable=False),
        sa.Column("timeline_id", _UUID, nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("parent_id", _UUID, nullable=True),
        sa.Column("origin", sa.String(10), nullable=False),
        sa.Column("schema_version", sa.SmallInteger(), nullable=False),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("is_complete", sa.Boolean(), nullable=False),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_storyboards_track_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["audio_version_id", "track_id"],
            ["studio_track_audio.id", "studio_track_audio.track_id"],
            name="fk_studio_storyboards_audio",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["timeline_id", "audio_version_id"],
            ["studio_audio_timelines.id", "studio_audio_timelines.audio_version_id"],
            name="fk_studio_storyboards_timeline",
            ondelete="NO ACTION",
        ),
        # The target of the parent key below and of the audio version's current pointer.
        sa.UniqueConstraint("id", "audio_version_id", name="uq_studio_storyboards_id_audio"),
        sa.ForeignKeyConstraint(
            ["parent_id", "audio_version_id"],
            ["studio_storyboards.id", "studio_storyboards.audio_version_id"],
            name="fk_studio_storyboards_parent",
        ),
        sa.UniqueConstraint(
            "audio_version_id", "version_number", name="uq_studio_storyboards_number"
        ),
        sa.UniqueConstraint(
            "audio_version_id",
            "parent_id",
            "content_hash",
            name="uq_studio_storyboards_content",
            postgresql_nulls_not_distinct=True,
        ),
        sa.CheckConstraint("version_number >= 1", name="ck_studio_storyboards_number"),
        sa.CheckConstraint("origin IN ('user', 'director')", name="ck_studio_storyboards_origin"),
    )
    op.create_index("ix_studio_storyboards_product_id", "studio_storyboards", ["product_id"])
    # The users and studio_tracks cascades find their rows by these.
    op.create_index("ix_studio_storyboards_user_id", "studio_storyboards", ["user_id"])
    op.create_index("ix_studio_storyboards_track_id", "studio_storyboards", ["track_id"])
    op.create_index(
        "ix_studio_storyboards_list",
        "studio_storyboards",
        ["audio_version_id", sa.text("version_number DESC")],
    )

    op.create_index("ix_studio_storyboards_timeline", "studio_storyboards", ["timeline_id"])

    # -- the audio version: the counter and the current pointer --------------------------------
    op.add_column(
        "studio_track_audio",
        sa.Column(
            "next_storyboard_number", sa.Integer(), nullable=False, server_default=sa.text("1")
        ),
    )
    op.add_column("studio_track_audio", sa.Column("current_storyboard_id", _UUID, nullable=True))
    op.create_foreign_key(
        "fk_studio_track_audio_current_storyboard",
        "studio_track_audio",
        "studio_storyboards",
        ["current_storyboard_id", "id"],
        ["id", "audio_version_id"],
    )

    op.add_column("studio_runs", sa.Column("result_storyboard_id", _UUID, nullable=True))
    op.create_foreign_key(
        "fk_studio_runs_result_storyboard_id",
        "studio_runs",
        "studio_storyboards",
        ["result_storyboard_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_constraint("ck_studio_runs_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_kind",
        "studio_runs",
        "kind IN ('plan', 'lyrics', 'revise_lyrics', 'storyboard')",
    )
    op.drop_constraint("ck_studio_runs_result_by_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_result_by_kind",
        "studio_runs",
        "(kind = 'plan' OR result_plan_version_id IS NULL)"
        " AND (kind IN ('lyrics', 'revise_lyrics') OR result_lyrics_version_id IS NULL)"
        " AND (kind = 'storyboard' OR result_storyboard_id IS NULL)",
    )


def downgrade() -> None:
    # Hold both tables through the check and drop so a concurrent write cannot slip in.
    op.execute("LOCK TABLE studio_storyboards, studio_runs IN ACCESS EXCLUSIVE MODE")
    # This also works in Alembic's offline SQL mode.
    op.execute(
        sa.text("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM studio_storyboards)
                OR EXISTS (SELECT 1 FROM studio_runs WHERE kind = 'storyboard')
            THEN
                RAISE EXCEPTION 'Cannot downgrade 066 while storyboards or storyboard runs exist';
            END IF;
        END $$;
        """)
    )
    op.drop_constraint("ck_studio_runs_result_by_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_result_by_kind",
        "studio_runs",
        "(kind = 'plan' OR result_plan_version_id IS NULL)"
        " AND (kind <> 'plan' OR result_lyrics_version_id IS NULL)",
    )
    op.drop_constraint("ck_studio_runs_kind", "studio_runs", type_="check")
    op.create_check_constraint(
        "ck_studio_runs_kind",
        "studio_runs",
        "kind IN ('plan', 'lyrics', 'revise_lyrics')",
    )
    op.drop_column("studio_runs", "result_storyboard_id")
    op.drop_constraint(
        "fk_studio_track_audio_current_storyboard", "studio_track_audio", type_="foreignkey"
    )
    op.drop_column("studio_track_audio", "current_storyboard_id")
    op.drop_column("studio_track_audio", "next_storyboard_number")
    op.drop_table("studio_storyboards")
    op.drop_table("library_audio_analyses")
