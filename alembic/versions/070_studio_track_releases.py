"""Studio track releases and audio-version protection.

Revision ID: 070
Revises: 069

``studio_track_releases`` records where one Studio track was released and may identify the audio
version that went out. Its track owner key cascades with the track. The same-track audio reference
uses NO ACTION so it is checked after a track cascade has removed both audio and release rows.

The NO ACTION audio reference also prevents deleting a released audio version while its release
still names it (D34); the application reports this as ``409 audio_version_is_released``. Clearing
the reference or deleting the release permits the audio delete.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "070"
down_revision: str | Sequence[str] | None = "069"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "studio_track_releases",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("track_id", _UUID, nullable=False),
        sa.Column("destination", sa.String(16), nullable=False),
        sa.Column("label", sa.String(80), nullable=True),
        sa.Column("url", sa.String(2048), nullable=True),
        sa.Column("released_on", sa.Date(), nullable=True),
        sa.Column("audio_version_id", _UUID, nullable=True),
        sa.Column("external_id", sa.String(128), nullable=True),
        sa.Column("note", sa.String(1000), nullable=True),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["track_id", "user_id", "product_id"],
            ["studio_tracks.id", "studio_tracks.user_id", "studio_tracks.product_id"],
            name="fk_studio_track_releases_track_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["audio_version_id", "track_id"],
            ["studio_track_audio.id", "studio_track_audio.track_id"],
            name="fk_studio_track_releases_audio_version",
            ondelete="NO ACTION",
        ),
        sa.CheckConstraint(
            "destination IN ('soundcloud', 'bandcamp', 'youtube', 'tiktok', 'suno', "
            "'spotify', 'apple_music', 'other', 'offline')",
            name="ck_studio_track_releases_destination",
        ),
        sa.CheckConstraint(
            "destination <> 'offline' OR url IS NULL",
            name="ck_studio_track_releases_offline_url",
        ),
        sa.CheckConstraint(
            "destination = 'offline' OR url IS NOT NULL",
            name="ck_studio_track_releases_online_url",
        ),
        sa.CheckConstraint(
            "destination NOT IN ('other', 'offline') OR label IS NOT NULL",
            name="ck_studio_track_releases_label_required",
        ),
    )
    op.create_index("ix_studio_track_releases_user_id", "studio_track_releases", ["user_id"])
    op.create_index("ix_studio_track_releases_product_id", "studio_track_releases", ["product_id"])
    op.create_index("ix_studio_track_releases_track_id", "studio_track_releases", ["track_id"])
    op.create_index(
        "uq_studio_track_releases_url",
        "studio_track_releases",
        ["track_id", "destination", "url"],
        unique=True,
        postgresql_where=sa.text("url IS NOT NULL"),
    )
    op.create_index(
        "ix_studio_track_releases_owner_order",
        "studio_track_releases",
        [
            "user_id",
            "product_id",
            sa.text("released_on DESC NULLS LAST"),
            sa.text("created_at DESC"),
            sa.text("id DESC"),
        ],
    )


def downgrade() -> None:
    op.drop_table("studio_track_releases")
