"""Studio final cuts: the picked takes and the song assembled into one music video.

Revision ID: 073
Revises: 072

* ``user_images.origin``: who made an upload. A constant default, so existing rows read ``upload``
  without a table rewrite. The studio's assembled videos (and their derivatives) are
  ``studio_final_cut``.
* ``studio_final_cuts``: one row per cut, a queue row until the worker assembles it. It snapshots the
  plan it was paid for (which take output covers which span), and pins the finished video through the
  library's hold.
* ``studio_final_cut_requests``: request-level idempotency records, including keys answered by
  de-duplication. Deleting a cut cascades to its keys.

The check lists are literals on purpose: this migration does not move when the enums do.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "073"
down_revision: str | Sequence[str] | None = "072"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)

UPLOAD_ORIGINS = ("upload", "studio_final_cut")
CUT_STATUSES = ("queued", "running", "completed", "failed")
CUT_ERROR_CODES = (
    "input_missing",
    "media_failed",
    "assembly_timeout",
    "too_large",
    "internal_error",
)
CUT_RESOLUTIONS = ("480p", "720p", "1080p")


def _in_list(column: str, values: tuple[str, ...]) -> str:
    rendered = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({rendered})"


def upgrade() -> None:
    op.add_column(
        "user_images",
        sa.Column("origin", sa.String(24), nullable=False, server_default=sa.text("'upload'")),
    )
    op.create_check_constraint(
        "ck_user_images_origin", "user_images", _in_list("origin", UPLOAD_ORIGINS)
    )

    op.create_table(
        "studio_final_cuts",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("audio_version_id", _UUID, nullable=False),
        sa.Column("storyboard_id", _UUID, nullable=True),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("error_code", sa.String(24), nullable=True),
        sa.Column("resolution", sa.String(8), nullable=False),
        sa.Column("width", sa.SmallInteger(), nullable=False),
        sa.Column("height", sa.SmallInteger(), nullable=False),
        sa.Column("fps", sa.SmallInteger(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("encoder_version", sa.SmallInteger(), nullable=False),
        sa.Column("audio_upload_id", _UUID, nullable=False),
        sa.Column("plan", postgresql.JSONB(), nullable=False),
        sa.Column("plan_hash", sa.String(64), nullable=False),
        sa.Column("price_tokens", sa.Integer(), nullable=False),
        sa.Column("billing_account_id", _UUID, nullable=True),
        sa.Column("attempts", sa.SmallInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("lease_token", _UUID, nullable=True),
        sa.Column("lease_expires_at", _TS, nullable=True),
        sa.Column("video_upload_id", _UUID, nullable=True),
        sa.Column("hold_id", _UUID, nullable=True),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("started_at", _TS, nullable=True),
        sa.Column("completed_at", _TS, nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["audio_version_id", "user_id", "product_id"],
            [
                "studio_track_audio.id",
                "studio_track_audio.user_id",
                "studio_track_audio.product_id",
            ],
            name="fk_studio_final_cuts_audio_owner",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["storyboard_id"],
            ["studio_storyboards.id"],
            name="fk_studio_final_cuts_storyboard",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["video_upload_id"],
            ["user_images.id"],
            name="fk_studio_final_cuts_video",
            ondelete="NO ACTION",
        ),
        sa.ForeignKeyConstraint(
            ["hold_id"],
            ["library_asset_holds.id"],
            name="fk_studio_final_cuts_hold",
            ondelete="NO ACTION",
        ),
        sa.CheckConstraint(_in_list("status", CUT_STATUSES), name="ck_studio_final_cuts_status"),
        sa.CheckConstraint(
            f"error_code IS NULL OR {_in_list('error_code', CUT_ERROR_CODES)}",
            name="ck_studio_final_cuts_error_code_value",
        ),
        sa.CheckConstraint(
            "(status = 'failed') = (error_code IS NOT NULL)",
            name="ck_studio_final_cuts_error_code",
        ),
        sa.CheckConstraint(
            _in_list("resolution", CUT_RESOLUTIONS), name="ck_studio_final_cuts_resolution"
        ),
        sa.CheckConstraint(
            "width > 0 AND height > 0 AND width % 2 = 0 AND height % 2 = 0",
            name="ck_studio_final_cuts_dimensions",
        ),
        sa.CheckConstraint("fps = 30", name="ck_studio_final_cuts_fps"),
        sa.CheckConstraint("duration_ms > 0", name="ck_studio_final_cuts_duration"),
        sa.CheckConstraint("price_tokens >= 0", name="ck_studio_final_cuts_price"),
        sa.CheckConstraint("attempts >= 0", name="ck_studio_final_cuts_attempts"),
        sa.CheckConstraint(
            "(status = 'running') = (lease_expires_at IS NOT NULL)",
            name="ck_studio_final_cuts_lease",
        ),
        sa.CheckConstraint(
            "(status = 'completed') = (video_upload_id IS NOT NULL AND hold_id IS NOT NULL)",
            name="ck_studio_final_cuts_result",
        ),
    )
    op.create_index("ix_studio_final_cuts_product_id", "studio_final_cuts", ["product_id"])
    op.create_index("ix_studio_final_cuts_user_id", "studio_final_cuts", ["user_id"])
    op.create_index(
        "ix_studio_final_cuts_audio",
        "studio_final_cuts",
        ["audio_version_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_studio_final_cuts_queued",
        "studio_final_cuts",
        ["created_at"],
        postgresql_where=sa.text("status = 'queued'"),
    )
    op.create_index(
        "ix_studio_final_cuts_in_flight_owner",
        "studio_final_cuts",
        ["user_id"],
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_index(
        "ix_studio_final_cuts_plan",
        "studio_final_cuts",
        ["audio_version_id", "plan_hash"],
    )

    op.create_table(
        "studio_final_cut_requests",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("final_cut_id", _UUID, nullable=False),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["final_cut_id"], ["studio_final_cuts.id"], ondelete="CASCADE"),
        sa.UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="uq_studio_final_cut_requests_user_idempotency",
        ),
    )
    op.create_index(
        "ix_studio_final_cut_requests_user_id", "studio_final_cut_requests", ["user_id"]
    )
    op.create_index(
        "ix_studio_final_cut_requests_product_id", "studio_final_cut_requests", ["product_id"]
    )
    op.create_index(
        "ix_studio_final_cut_requests_final_cut_id", "studio_final_cut_requests", ["final_cut_id"]
    )


def downgrade() -> None:
    op.drop_table("studio_final_cut_requests")
    op.drop_table("studio_final_cuts")
    # Without their rows these holds would pin the videos for ever.
    op.execute("DELETE FROM library_asset_holds WHERE holder_kind = 'studio.final_cut'")
    op.drop_constraint("ck_user_images_origin", "user_images", type_="check")
    op.drop_column("user_images", "origin")
