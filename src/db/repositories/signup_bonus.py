"""Persistence for the sign-up bonus setting and the bonuses users earned."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from src.core.enums import SignupBonusStatus
from src.db.models.signup_bonus import SignupBonus, SignupBonusSettings
from src.db.models.user import User

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class SignupBonusTotals:
    """How many bonuses a product paid out, and how many wait."""

    granted: int
    granted_tokens: int
    granted_recently: int
    held: int


class SignupBonusRepository:
    """Queries over ``signup_bonus_settings`` and ``signup_bonuses``. Never commits."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # Settings

    async def get_settings(
        self, product_id: str, *, for_update: bool = False
    ) -> SignupBonusSettings | None:
        """The product's setting; ``for_update`` serializes with every bonus of the product."""
        statement = select(SignupBonusSettings).where(SignupBonusSettings.product_id == product_id)
        if for_update:
            # The row may be in the session already: read what the lock waited for.
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def lock_or_create_settings(
        self, product_id: str, *, default_daily_limit: int
    ) -> SignupBonusSettings:
        """The product's locked setting, created without a bonus on first use.

        ``FOR UPDATE`` can't lock a row that doesn't exist, so two first changes would each start
        from the defaults and one would undo the other. The insert makes the second one wait.
        """
        await self._session.execute(
            insert(SignupBonusSettings)
            .values(product_id=product_id, tokens=0, daily_limit=default_daily_limit)
            .on_conflict_do_nothing()
        )
        settings = await self.get_settings(product_id, for_update=True)
        if settings is None:
            raise RuntimeError("signup_bonus_settings row vanished after its insert")
        return settings

    # Bonuses

    async def add(
        self,
        *,
        id: UUID,
        user_id: UUID,
        product_id: str,
        inbox_key: str,
        tokens: int,
        status: SignupBonusStatus,
        now: datetime,
    ) -> bool:
        """Record a bonus. ``False``: this user, or this inbox on this product, had one already."""
        statement = (
            insert(SignupBonus)
            .values(
                id=id,
                user_id=user_id,
                product_id=product_id,
                inbox_key=inbox_key,
                tokens=tokens,
                status=status.value,
                created_at=now,
                granted_at=now if status is SignupBonusStatus.GRANTED else None,
            )
            .on_conflict_do_nothing()
            .returning(SignupBonus.id)
        )
        return (await self._session.execute(statement)).scalar_one_or_none() is not None

    async def count_since(self, product_id: str, status: SignupBonusStatus, since: datetime) -> int:
        """Bonuses in ``status`` that were *earned* at or after ``since``, whenever they were paid."""
        statement = select(func.count()).where(
            SignupBonus.product_id == product_id,
            SignupBonus.status == status.value,
            SignupBonus.created_at >= since,
        )
        return (await self._session.execute(statement)).scalar_one()

    async def claim_held(self, product_id: str, *, limit: int) -> Sequence[SignupBonus]:
        """Lock the oldest held bonuses whose user still has the account."""
        statement = (
            select(SignupBonus)
            .join(User, User.id == SignupBonus.user_id)
            .where(
                SignupBonus.product_id == product_id,
                SignupBonus.status == SignupBonusStatus.HELD.value,
                User.is_active.is_(True),
            )
            .order_by(SignupBonus.created_at, SignupBonus.id)
            .limit(limit)
            .with_for_update(of=SignupBonus, skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return (await self._session.execute(statement)).scalars().all()

    async def mark_granted(self, bonuses: Sequence[SignupBonus], *, now: datetime) -> None:
        """Turn bonuses locked by :meth:`claim_held` into granted ones."""
        for bonus in bonuses:
            bonus.status = SignupBonusStatus.GRANTED.value
            bonus.granted_at = now
        await self._session.flush()

    async def totals(self, product_id: str, *, since: datetime) -> SignupBonusTotals:
        """Aggregates for the admin panel. Held bonuses of closed accounts are left out."""
        granted = SignupBonus.status == SignupBonusStatus.GRANTED.value
        statement = (
            select(
                func.count().filter(granted),
                func.coalesce(func.sum(SignupBonus.tokens).filter(granted), 0),
                func.count().filter(granted, SignupBonus.created_at >= since),
                func.count().filter(~granted, User.is_active.is_(True)),
            )
            .select_from(SignupBonus)
            .join(User, User.id == SignupBonus.user_id)
            .where(SignupBonus.product_id == product_id)
        )
        total, tokens, recent, held = (await self._session.execute(statement)).one()
        return SignupBonusTotals(
            granted=total, granted_tokens=int(tokens), granted_recently=recent, held=held
        )
