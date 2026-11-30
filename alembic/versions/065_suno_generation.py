"""Suno generation (S2b): generation jobs, their song versions, and the artist's default voice.

Revision ID: 065
Revises: 064
Create Date: 2026-11-29 12:00:00.000000

See ``src/db/models/studio.py::StudioSunoGeneration`` and ``StudioSunoSong``.

* ``studio_suno_generations`` - a job that makes songs of a track on the user's own Suno account.
  ``payload`` is the exact Suno request body, frozen when the request is accepted. The composite
  owner foreign key ``(track_id, user_id, product_id)`` ties a row to its track's owner and
  cascades. ``plan_version_id`` / ``lyrics_version_id`` are ``ON DELETE SET NULL``. The state
  CHECKs tie ``error_code`` to ``failed``, ``finished_at`` to the two terminal statuses and
  ``submitted_at`` to the statuses that come after the submit (a ``failed`` row may have either).
* ``studio_suno_songs`` - one row per song a generation returned. ``(generation_id, track_id)``
  references the generation (``CASCADE``), so a song belongs to its generation's track. One row
  per Suno song and owner. There is **no column naming the audio version** a kept song became:
  that is a join on ``studio_track_audio`` by the Suno song id.
* ``studio_artists.suno_voice_id`` - the artist's default Suno voice (format-checked only).
* ``studio_usage`` - the kind CHECK gains ``suno_generation``.

The names and kinds are spelled out here because a migration never imports ``src``.

Downgrade drops both tables and the column, deletes the ``suno_generation`` ledger rows (the old
CHECK would refuse them; the ledger only ever matters for one hour) and restores the CHECK.
**The list of generated songs is lost.** The songs themselves stay in the user's Suno library, and
audio versions that were kept from them are untouched.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "065"
down_revision: str | Sequence[str] | None = "064"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)
_ACTIVE = sa.text("status IN ('queued', 'submitted')")


def upgrade() -> None:
    """Upgrade database schema."""
    # -- generation jobs ---------------------------------------------------------------------
    op.create_table(
        "studio_suno_generations",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("track_id", _UUID, nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("plan_version_id", _UUID, nullable=True),
        sa.Column("lyrics_version_id", _UUID, nullable=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("voice_source", sa.String(10), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("revision", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_attempt_at", _TS, nullable=False),
        sa.Column("lease_expires_at", _TS, nullable=True),
        sa.Column("error_code", sa.String(60), nullable=True),
        sa.Column("suno_code", sa.String(40), nullable=True),
        sa.Column("submitted_at", _TS, nullable=True),
        sa.Column("finished_at", _TS, nullable=True),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_suno_generations_track_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["plan_version_id"],
            ["studio_document_versions.id"],
            name="fk_studio_suno_generations_plan_version",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["lyrics_version_id"],
            ["studio_document_versions.id"],
            name="fk_studio_suno_generations_lyrics_version",
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "user_id", "idempotency_key", name="uq_studio_suno_generations_user_idempotency"
        ),
        sa.UniqueConstraint("id", "track_id", name="uq_studio_suno_generations_id_track"),
        sa.CheckConstraint(
            "status IN ('queued', 'submitted', 'succeeded', 'failed')",
            name="ck_studio_suno_generations_status",
        ),
        sa.CheckConstraint(
            "voice_source IN ('artist', 'request', 'none')",
            name="ck_studio_suno_generations_voice_source",
        ),
        sa.CheckConstraint("revision >= 1", name="ck_studio_suno_generations_revision"),
        sa.CheckConstraint("attempts >= 0", name="ck_studio_suno_generations_attempts"),
        sa.CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)",
            name="ck_studio_suno_generations_error_code",
        ),
        sa.CheckConstraint(
            "suno_code IS NULL OR (status = 'failed' AND suno_code ~ '^[a-z][a-z0-9_]{0,39}$')",
            name="ck_studio_suno_generations_suno_code",
        ),
        sa.CheckConstraint(
            "(status IN ('succeeded', 'failed')) = (finished_at IS NOT NULL)",
            name="ck_studio_suno_generations_finished",
        ),
        sa.CheckConstraint(
            "status <> 'queued' OR submitted_at IS NULL",
            name="ck_studio_suno_generations_queued_unsubmitted",
        ),
        sa.CheckConstraint(
            "status NOT IN ('submitted', 'succeeded') OR submitted_at IS NOT NULL",
            name="ck_studio_suno_generations_submitted_at",
        ),
    )
    op.create_index(
        "ix_studio_suno_generations_product_id", "studio_suno_generations", ["product_id"]
    )
    op.create_index(
        "ix_studio_suno_generations_due",
        "studio_suno_generations",
        ["status", "next_attempt_at"],
        postgresql_where=_ACTIVE,
    )
    op.create_index(
        "ix_studio_suno_generations_track_created",
        "studio_suno_generations",
        ["track_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_studio_suno_generations_active_owner",
        "studio_suno_generations",
        ["user_id", "product_id"],
        postgresql_where=_ACTIVE,
    )
    op.create_index(
        "ix_studio_suno_generations_plan_version",
        "studio_suno_generations",
        ["plan_version_id"],
        postgresql_where=sa.text("plan_version_id IS NOT NULL"),
    )
    op.create_index(
        "ix_studio_suno_generations_lyrics_version",
        "studio_suno_generations",
        ["lyrics_version_id"],
        postgresql_where=sa.text("lyrics_version_id IS NOT NULL"),
    )

    # -- song versions -----------------------------------------------------------------------
    op.create_table(
        "studio_suno_songs",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("generation_id", _UUID, nullable=False),
        sa.Column("track_id", _UUID, nullable=False),
        sa.Column("external_ref", sa.String(64), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("title", sa.String(256), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("image_url", sa.Text(), nullable=True),
        sa.Column("song_url", sa.Text(), nullable=True),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_suno_songs_track_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["generation_id", "track_id"],
            ["studio_suno_generations.id", "studio_suno_generations.track_id"],
            name="fk_studio_suno_songs_generation",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "generation_id", "position", name="uq_studio_suno_songs_generation_position"
        ),
        sa.UniqueConstraint(
            "user_id", "product_id", "external_ref", name="uq_studio_suno_songs_owner_external_ref"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'streaming', 'complete', 'error')",
            name="ck_studio_suno_songs_status",
        ),
        sa.CheckConstraint("position >= 0", name="ck_studio_suno_songs_position"),
        sa.CheckConstraint("duration_ms > 0", name="ck_studio_suno_songs_duration"),
    )
    op.create_index("ix_studio_suno_songs_product_id", "studio_suno_songs", ["product_id"])
    op.create_index(
        "ix_studio_suno_songs_track_created",
        "studio_suno_songs",
        ["track_id", sa.text("created_at DESC")],
    )

    # -- the artist's default voice ------------------------------------------------------------
    op.add_column("studio_artists", sa.Column("suno_voice_id", sa.String(64), nullable=True))
    op.create_check_constraint(
        "ck_studio_artists_suno_voice_id",
        "studio_artists",
        "suno_voice_id ~ '^[A-Za-z0-9-]{1,64}$'",
    )

    # -- the usage ledger ----------------------------------------------------------------------
    op.drop_constraint("ck_studio_usage_kind", "studio_usage", type_="check")
    op.create_check_constraint(
        "ck_studio_usage_kind",
        "studio_usage",
        "kind IN ('chat_message', 'memory_draft', 'run', 'suno_import', 'suno_generation')",
    )


def downgrade() -> None:
    """Downgrade database schema.

    Drops the generations and their song lists (the songs stay in the user's Suno library; audio
    versions kept from them are untouched), the artists' default voices and the
    ``suno_generation`` ledger rows.
    """
    op.execute(sa.text("DELETE FROM studio_usage WHERE kind = 'suno_generation'"))
    op.drop_constraint("ck_studio_usage_kind", "studio_usage", type_="check")
    op.create_check_constraint(
        "ck_studio_usage_kind",
        "studio_usage",
        "kind IN ('chat_message', 'memory_draft', 'run', 'suno_import')",
    )

    op.drop_constraint("ck_studio_artists_suno_voice_id", "studio_artists", type_="check")
    op.drop_column("studio_artists", "suno_voice_id")

    op.drop_table("studio_suno_songs")
    op.drop_table("studio_suno_generations")
