"""A user's connected account at a third-party service (SL-2).

One row per user, product and provider; connecting again replaces it. Both tokens are stored only
as AES-256-GCM ciphertext (``nonce || ciphertext+tag``) bound to this row's provider, user and
product, under the key ``key_id`` names; no column holds a token in the clear, and there is no
column for the provider's user id, handle or name.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.core.enums import ExternalLinkStatus, ExternalProvider
from src.core.uid import new_id
from src.db.models.base import Base

__all__ = ["EXTERNAL_KEY_ID_MAX", "ExternalAccountLink"]

EXTERNAL_KEY_ID_MAX = 32
"""Characters of an encryption key id (``EXTERNAL_TOKEN_KEYS``)."""


def _in_list(column: str, enum: type[StrEnum]) -> str:
    values = ", ".join(f"'{member.value}'" for member in enum)
    return f"{column} IN ({values})"


class ExternalAccountLink(Base):
    """A user's connection to their own account at ``provider``."""

    __tablename__ = "external_account_links"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=new_id)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    scopes: Mapped[str] = mapped_column(Text, nullable=False)
    """The granted scope string exactly as the provider returned it."""
    access_token_enc: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    refresh_token_enc: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    key_id: Mapped[str] = mapped_column(String(EXTERNAL_KEY_ID_MAX), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    """When the account was (last) connected."""
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP")
    )
    """Moves on every change of the row; a token read before it moved is outdated."""

    __table_args__ = (
        UniqueConstraint(
            "user_id", "product_id", "provider", name="uq_external_account_links_owner_provider"
        ),
        CheckConstraint(
            _in_list("provider", ExternalProvider), name="ck_external_account_links_provider"
        ),
        CheckConstraint(
            _in_list("status", ExternalLinkStatus), name="ck_external_account_links_status"
        ),
    )

    def __repr__(self) -> str:
        return f"<ExternalAccountLink {self.id} {self.provider} {self.status}>"
