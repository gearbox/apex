"""Sign-up bonus: the per-product setting and one row per user who earned a bonus."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.db.models.base import Base


class SignupBonusSettings(Base):
    """What a new user of one product gets. No row, or ``tokens = 0``, means no bonus.

    The row is also the lock that serializes bonuses of a product, so the daily limit is exact.
    """

    __tablename__ = "signup_bonus_settings"

    product_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    daily_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    """Of the bonuses earned in the last 24 hours, how many are paid immediately; the rest are held."""
    updated_by: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "users.id", name="fk_signup_bonus_settings_updated_by_users", ondelete="SET NULL"
        ),
        nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )

    __table_args__ = (
        CheckConstraint("tokens >= 0", name="ck_signup_bonus_settings_tokens"),
        CheckConstraint("daily_limit >= 1", name="ck_signup_bonus_settings_daily_limit"),
    )


class SignupBonus(Base):
    """The bonus one user earned by proving an inbox: ``held → granted``, or ``granted`` at once.

    ``tokens`` is the amount on the day the user verified and never changes. The ledger row carries
    this row's id in its metadata. At most one per user, and one per inbox and product, so closing
    the account or using an alias doesn't earn a second one.
    """

    __tablename__ = "signup_bonuses"

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", name="fk_signup_bonuses_user_id_users", ondelete="CASCADE"),
        nullable=False,
    )
    product_id: Mapped[str] = mapped_column(String(32), nullable=False)
    inbox_key: Mapped[str] = mapped_column(String(64), nullable=False)
    tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # When it was earned. No server default on purpose: CURRENT_TIMESTAMP is the start of the
    # transaction, which may be long before the settings lock was won.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    granted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("user_id", name="uq_signup_bonuses_user_id"),
        UniqueConstraint("product_id", "inbox_key", name="uq_signup_bonuses_product_inbox"),
        CheckConstraint("tokens > 0", name="ck_signup_bonuses_tokens"),
        CheckConstraint("status IN ('granted', 'held')", name="ck_signup_bonuses_status"),
        CheckConstraint(
            "(status = 'granted') = (granted_at IS NOT NULL)", name="ck_signup_bonuses_granted_at"
        ),
        Index("ix_signup_bonuses_product_status_created", "product_id", "status", "created_at"),
    )
