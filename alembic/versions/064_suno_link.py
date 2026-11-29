"""Suno link: connected external accounts, and a usage ledger that is no longer LLM-only.

Revision ID: 064
Revises: 063
Create Date: 2026-11-28 12:00:00.000000

* ``external_account_links`` - a user's own account at a third-party service (see
  ``src/db/models/external_account.py``): one row per user, product and provider, with both tokens
  as AES-256-GCM ciphertext under a named key, and ``active`` / ``reauth_required``. There is no
  column for the provider's user id.
* ``studio_track_audio`` - ``origin`` admits ``suno``; ``external_provider`` / ``external_ref``
  name the imported song, set exactly when ``origin = 'suno'``, with a partial index for the
  lookup that reuses a song's stored file.
* ``studio_llm_usage`` is renamed to ``studio_usage``, with its primary key, its foreign key, its
  window index and its CHECK, and the CHECK gains ``suno_import`` (the hourly limit of Suno song
  imports counts the same append-only ledger). A pure rename: no row changes.

The names and kinds are spelled out here because a migration never imports ``src``.

Downgrade **refuses** (raises) while any audio version came from Suno: the previous code knows no
such origin. Otherwise it restores the old names and CHECKs. It first deletes the ``suno_import`` ledger rows, which
the old CHECK would refuse: the ledger only ever matters for one hour. It drops
``external_account_links``: **the stored tokens are lost** and every user has to connect again,
which is acceptable for a downgrade (the previous code has no use for them).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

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


_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    """Upgrade database schema."""
    # -- connected external accounts -----------------------------------------------------------
    op.create_table(
        "external_account_links",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=False),
        sa.Column("access_token_enc", sa.LargeBinary(), nullable=False),
        sa.Column("refresh_token_enc", sa.LargeBinary(), nullable=False),
        sa.Column("access_expires_at", _TS, nullable=False),
        sa.Column("key_id", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("updated_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        # One link per provider per user; its leading user_id also serves the users cascade.
        sa.UniqueConstraint(
            "user_id", "product_id", "provider", name="uq_external_account_links_owner_provider"
        ),
        sa.CheckConstraint("provider IN ('suno')", name="ck_external_account_links_provider"),
        sa.CheckConstraint(
            "status IN ('active', 'reauth_required')", name="ck_external_account_links_status"
        ),
    )
    op.create_index(
        "ix_external_account_links_product_id", "external_account_links", ["product_id"]
    )

    # -- track audio imported from Suno --------------------------------------------------------
    op.drop_constraint("ck_studio_track_audio_origin", "studio_track_audio", type_="check")
    op.create_check_constraint(
        "ck_studio_track_audio_origin", "studio_track_audio", "origin IN ('upload', 'suno')"
    )
    op.add_column(
        "studio_track_audio", sa.Column("external_provider", sa.String(16), nullable=True)
    )
    op.add_column("studio_track_audio", sa.Column("external_ref", sa.String(64), nullable=True))
    op.create_check_constraint(
        "ck_studio_track_audio_external",
        "studio_track_audio",
        "(origin = 'suno') = (external_provider IS NOT NULL)"
        " AND (external_provider IS NULL) = (external_ref IS NULL)",
    )
    op.create_index(
        "ix_studio_track_audio_external",
        "studio_track_audio",
        ["user_id", "product_id", "external_provider", "external_ref"],
        postgresql_where=sa.text("external_ref IS NOT NULL"),
    )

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
    """Downgrade database schema (drops the stored tokens and the ``suno_import`` ledger rows).

    Raises:
        RuntimeError: An audio version came from Suno. Delete those versions first.
    """
    imported = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM studio_track_audio WHERE origin = 'suno'"))
        .scalar_one()
    )
    if imported:
        raise RuntimeError(
            f"cannot downgrade to 063: {imported} studio audio version(s) were imported from "
            "Suno, which the previous code does not know. Delete them first."
        )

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

    op.drop_index("ix_studio_track_audio_external", table_name="studio_track_audio")
    op.drop_constraint("ck_studio_track_audio_external", "studio_track_audio", type_="check")
    op.drop_column("studio_track_audio", "external_ref")
    op.drop_column("studio_track_audio", "external_provider")
    op.drop_constraint("ck_studio_track_audio_origin", "studio_track_audio", type_="check")
    op.create_check_constraint(
        "ck_studio_track_audio_origin", "studio_track_audio", "origin IN ('upload')"
    )

    op.drop_table("external_account_links")
