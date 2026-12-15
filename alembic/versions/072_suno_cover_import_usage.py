"""Count Suno cover imports in the shared hourly import quota.

Revision ID: 072
Revises: 071
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "072"
down_revision: str | Sequence[str] | None = "071"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_studio_usage_kind", "studio_usage", type_="check")
    op.create_check_constraint(
        "ck_studio_usage_kind",
        "studio_usage",
        "kind IN ('chat_message', 'memory_draft', 'run', 'suno_import', 'suno_generation', "
        "'suno_cover_import')",
    )


def downgrade() -> None:
    op.execute(sa.text("DELETE FROM studio_usage WHERE kind = 'suno_cover_import'"))
    op.drop_constraint("ck_studio_usage_kind", "studio_usage", type_="check")
    op.create_check_constraint(
        "ck_studio_usage_kind",
        "studio_usage",
        "kind IN ('chat_message', 'memory_draft', 'run', 'suno_import', 'suno_generation')",
    )
