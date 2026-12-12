"""MCP OAuth server: registered clients, grants and token digests.

Revision ID: 069
Revises: 068
Create Date: 2026-12-12 12:00:00.000000

* ``mcp_oauth_clients`` - public clients registered dynamically (RFC 7591).
* ``mcp_oauth_grants`` - one user's approval of one client; at most one live grant per user and
  client. Revoking a grant ends every token it issued.
* ``mcp_oauth_tokens`` - digests of access and refresh tokens; the tokens are never stored.

The names and kinds are spelled out here because a migration never imports ``src``.

Downgrade drops the three tables: every connected app has to sign in again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "069"
down_revision: str | Sequence[str] | None = "068"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TS = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
_UUID = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    """Upgrade database schema."""
    op.create_table(
        "mcp_oauth_clients",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("client_id", sa.String(64), nullable=False),
        sa.Column("client_name", sa.String(128), nullable=True),
        sa.Column("client_uri", sa.String(512), nullable=True),
        sa.Column("redirect_uris", postgresql.ARRAY(sa.String(512)), nullable=False),
        sa.Column("application_type", sa.String(16), nullable=True),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("last_authorized_at", _TS, nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("client_id", name="uq_mcp_oauth_clients_client_id"),
        sa.CheckConstraint(
            "cardinality(redirect_uris) BETWEEN 1 AND 5",
            name="ck_mcp_oauth_clients_redirect_uri_count",
        ),
    )
    op.create_index(
        "ix_mcp_oauth_clients_unused",
        "mcp_oauth_clients",
        ["created_at"],
        postgresql_where=sa.text("last_authorized_at IS NULL"),
    )

    op.create_table(
        "mcp_oauth_grants",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("user_id", _UUID, nullable=False),
        sa.Column("client_pk", _UUID, nullable=False),
        sa.Column("scope", sa.String(128), nullable=False),
        sa.Column("resource", sa.String(512), nullable=False),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.Column("last_refreshed_at", _TS, nullable=True),
        sa.Column("refresh_expires_at", _TS, nullable=False),
        sa.Column("revoked_at", _TS, nullable=True),
        sa.Column("revoked_reason", sa.String(32), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_pk"], ["mcp_oauth_clients.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "(revoked_at IS NULL) = (revoked_reason IS NULL)",
            name="ck_mcp_oauth_grants_revocation_complete",
        ),
        sa.CheckConstraint(
            "revoked_reason IN ('user_disconnected', 'superseded', 'sessions_terminated', "
            "'refresh_reuse', 'client_revoked')",
            name="ck_mcp_oauth_grants_revoked_reason",
        ),
    )
    op.create_index(
        "uq_mcp_oauth_grants_one_active",
        "mcp_oauth_grants",
        ["user_id", "client_pk"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "ix_mcp_oauth_grants_active_owner",
        "mcp_oauth_grants",
        ["user_id", "product_id"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "ix_mcp_oauth_grants_revoked",
        "mcp_oauth_grants",
        ["revoked_at"],
        postgresql_where=sa.text("revoked_at IS NOT NULL"),
    )
    # The unused-client sweep cascades through client_pk, the grant sweep through grant_id.
    op.create_index("ix_mcp_oauth_grants_client_pk", "mcp_oauth_grants", ["client_pk"])

    op.create_table(
        "mcp_oauth_tokens",
        sa.Column("id", _UUID, nullable=False),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("grant_id", _UUID, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.CHAR(64), nullable=False),
        sa.Column("expires_at", _TS, nullable=False),
        sa.Column("rotated_at", _TS, nullable=True),
        sa.Column("created_at", _TS, server_default=_NOW, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["grant_id"], ["mcp_oauth_grants.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("token_hash", name="uq_mcp_oauth_tokens_token_hash"),
        sa.CheckConstraint("kind IN ('access', 'refresh')", name="ck_mcp_oauth_tokens_kind"),
        sa.CheckConstraint(
            "kind = 'refresh' OR rotated_at IS NULL", name="ck_mcp_oauth_tokens_rotation"
        ),
    )
    op.create_index("ix_mcp_oauth_tokens_expires_at", "mcp_oauth_tokens", ["expires_at"])
    op.create_index("ix_mcp_oauth_tokens_grant_id", "mcp_oauth_tokens", ["grant_id"])


def downgrade() -> None:
    """Downgrade database schema."""
    op.drop_table("mcp_oauth_tokens")
    op.drop_table("mcp_oauth_grants")
    op.drop_table("mcp_oauth_clients")
