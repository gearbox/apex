"""Studio manual release kit (S5a).

Revision ID: 071
Revises: 070

Tracks gain an optional caption, story and artwork pointer; Studio project profiles gain an
artwork pointer. The artwork pointers reference library holds with ``NO ACTION``: a hold cannot
be deleted while a track or profile points at it, while a user hard delete removes both in one
statement and therefore remains order-independent. Downgrade removes the artwork holds without
re-arming retention, following the 061 precedent: a downgrade is an operator action on a test or
staging database.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "071"
down_revision: str | Sequence[str] | None = "070"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.add_column("studio_tracks", sa.Column("caption", sa.String(140), nullable=True))
    op.add_column("studio_tracks", sa.Column("story", sa.Text(), nullable=True))
    for table in ("studio_tracks", "studio_project_profiles"):
        op.add_column(table, sa.Column("artwork_hold_id", _UUID, nullable=True))
        op.create_unique_constraint(f"uq_{table}_artwork_hold", table, ["artwork_hold_id"])
        op.create_foreign_key(
            f"fk_{table}_artwork_hold",
            table,
            "library_asset_holds",
            ["artwork_hold_id"],
            ["id"],
            ondelete="NO ACTION",
        )


def downgrade() -> None:
    for table in ("studio_project_profiles", "studio_tracks"):
        op.drop_constraint(f"fk_{table}_artwork_hold", table, type_="foreignkey")
        op.drop_constraint(f"uq_{table}_artwork_hold", table, type_="unique")
        op.drop_column(table, "artwork_hold_id")
    op.drop_column("studio_tracks", "story")
    op.drop_column("studio_tracks", "caption")
    op.execute(
        sa.text(
            "DELETE FROM library_asset_holds "
            "WHERE holder_kind IN ('studio.track_artwork', 'studio.project_artwork')"
        )
    )
