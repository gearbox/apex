"""The MCP OAuth server's durable state: registered clients, grants and token digests.

A **grant** is one user's approval of one client ("a connected app"). A token is valid only
while its own ``expires_at`` is in the future **and** its grant is not revoked: tokens carry no
revoked flag of their own, so revoking a grant ends everything it issued. Tokens are stored as
digests only. Pending authorizations and codes are short-lived and live in Redis.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CHAR,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.core.enums import McpGrantRevokedReason, McpTokenKind
from src.core.uid import new_id
from src.db.models.base import Base

__all__ = ["McpOAuthClient", "McpOAuthGrant", "McpOAuthToken"]


def _in_list(column: str, enum: type[StrEnum]) -> str:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return f"{column} IN ({values})"


class McpOAuthClient(Base):
    """A dynamically registered public client (RFC 7591)."""

    __tablename__ = "mcp_oauth_clients"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    client_name: Mapped[str | None] = mapped_column(String(128))
    client_uri: Mapped[str | None] = mapped_column(String(512))
    """Stored as given, never fetched."""
    redirect_uris: Mapped[list[str]] = mapped_column(ARRAY(String(512)), nullable=False)
    application_type: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    last_authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    """Set at every code exchange; ``NULL`` means the client was never used."""

    __table_args__ = (
        UniqueConstraint("client_id", name="uq_mcp_oauth_clients_client_id"),
        CheckConstraint(
            "cardinality(redirect_uris) BETWEEN 1 AND 5",
            name="ck_mcp_oauth_clients_redirect_uri_count",
        ),
        Index(
            "ix_mcp_oauth_clients_unused",
            "created_at",
            postgresql_where=text("last_authorized_at IS NULL"),
        ),
    )


class McpOAuthGrant(Base):
    """One user's approval of one client."""

    __tablename__ = "mcp_oauth_grants"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    client_pk: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("mcp_oauth_clients.id", ondelete="CASCADE"),
        nullable=False,
    )
    scope: Mapped[str] = mapped_column(String(128), nullable=False)
    resource: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    """Moved forward by every rotation; past it the grant can never issue a token again."""
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_reason: Mapped[str | None] = mapped_column(String(32))

    __table_args__ = (
        CheckConstraint(
            "(revoked_at IS NULL) = (revoked_reason IS NULL)",
            name="ck_mcp_oauth_grants_revocation_complete",
        ),
        CheckConstraint(
            _in_list("revoked_reason", McpGrantRevokedReason),
            name="ck_mcp_oauth_grants_revoked_reason",
        ),
        Index(
            "uq_mcp_oauth_grants_one_active",
            "user_id",
            "client_pk",
            unique=True,
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "ix_mcp_oauth_grants_active_owner",
            "user_id",
            "product_id",
            postgresql_where=text("revoked_at IS NULL"),
        ),
        Index(
            "ix_mcp_oauth_grants_revoked",
            "revoked_at",
            postgresql_where=text("revoked_at IS NOT NULL"),
        ),
        Index("ix_mcp_oauth_grants_client_pk", "client_pk"),
    )


class McpOAuthToken(Base):
    """The digest of one issued access or refresh token."""

    __tablename__ = "mcp_oauth_tokens"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    grant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    token_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    """``hash_token()`` of the token; the token itself is never stored."""
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    """Refresh tokens only: when this one was spent."""
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_mcp_oauth_tokens_token_hash"),
        CheckConstraint(_in_list("kind", McpTokenKind), name="ck_mcp_oauth_tokens_kind"),
        CheckConstraint(
            "kind = 'refresh' OR rotated_at IS NULL", name="ck_mcp_oauth_tokens_rotation"
        ),
        Index("ix_mcp_oauth_tokens_expires_at", "expires_at"),
        Index("ix_mcp_oauth_tokens_grant_id", "grant_id"),
    )
