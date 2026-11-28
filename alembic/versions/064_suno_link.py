"""Suno link: the usage ledger is no longer LLM-only.

Revision ID: 064
Revises: 063
Create Date: 2026-11-28 12:00:00.000000

* ``studio_llm_usage`` is renamed to ``studio_usage``, with its primary key, its foreign key, its
  window index and its CHECK, and the CHECK gains ``suno_import`` (the hourly limit of Suno song
  imports counts the same append-only ledger). A pure rename: no row changes.

The names and kinds are spelled out here because a migration never imports ``src``.

Downgrade restores the old names and CHECK. It first deletes the ``suno_import`` ledger rows, which
the old CHECK would refuse: the ledger only ever matters for one hour.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "064"
down_revision: str | Sequence[str] | None = "063"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (old name, new name) of the constraints PostgreSQL named after the table. Renaming the primary
# key constraint renames its index with it.
_LEDGER_CONSTRAINTS = (
    ("studio_llm_usage_pkey", "studio_usage_pkey"),
    ("studio_llm_usage_user_id_fkey", "studio_usage_user_id_fkey"),
)


def upgrade() -> None:
    """Upgrade database schema."""
    # -- the usage ledger ----------------------------------------------------------------------
    op.rename_table("studio_llm_usage", "studio_usage")
    for old, new in _LEDGER_CONSTRAINTS:
        op.execute(sa.text(f"ALTER TABLE studio_usage RENAME CONSTRAINT {old} TO {new}"))
    op.execute(sa.text("ALTER INDEX ix_studio_llm_usage_window RENAME TO ix_studio_usage_window"))
    op.drop_constraint("ck_studio_llm_usage_kind", "studio_usage", type_="check")
    op.create_check_constraint(
        "ck_studio_usage_kind",
        "studio_usage",
        "kind IN ('chat_message', 'memory_draft', 'run', 'suno_import')",
    )


def downgrade() -> None:
    """Downgrade database schema (drops the ``suno_import`` ledger rows)."""
    op.execute(sa.text("DELETE FROM studio_usage WHERE kind = 'suno_import'"))
    op.drop_constraint("ck_studio_usage_kind", "studio_usage", type_="check")
    op.create_check_constraint(
        "ck_studio_llm_usage_kind",
        "studio_usage",
        "kind IN ('chat_message', 'memory_draft', 'run')",
    )
    op.execute(sa.text("ALTER INDEX ix_studio_usage_window RENAME TO ix_studio_llm_usage_window"))
    for old, new in _LEDGER_CONSTRAINTS:
        op.execute(sa.text(f"ALTER TABLE studio_usage RENAME CONSTRAINT {new} TO {old}"))
    op.rename_table("studio_usage", "studio_llm_usage")
