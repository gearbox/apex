"""Sign-up bonus: tokens for a new user who has proved an email address.

Every path that verifies an email calls :meth:`SignupBonusService.grant` in the same transaction,
so "verified" and "bonus decided" can't come apart. The product's settings row is locked while a
bonus is decided: the daily limit is exact, and an admin's new amount applies to the next bonus.

Lock order: ``signup_bonus_settings`` → ``signup_bonuses`` → ``token_accounts``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import structlog

from src.api.schemas.ops_events import OpsEventType, SignupBonusHeldOpsPayload
from src.core.enums import SignupBonusStatus
from src.core.inbox_key import inbox_key
from src.core.uid import new_id
from src.db.models.admin import AdminAuditLog
from src.db.repositories.admin import AdminRepository
from src.db.repositories.signup_bonus import SignupBonusRepository, SignupBonusTotals

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.billing import BalanceEvent, BillingResult, BillingService
    from src.api.services.ops_event_bus import OpsEventBus
    from src.db.models import User

logger = structlog.get_logger(__name__)

LIMIT_WINDOW: Final = timedelta(hours=24)
DEFAULT_DAILY_LIMIT: Final = 100
"""Shown for a product nobody has configured; saved with the first amount."""
RELEASE_BATCH: Final = 200


@dataclass(frozen=True, slots=True)
class GrantedSignupBonus:
    """A paid-out bonus. Publish ``event`` only after the caller's commit."""

    tokens: int
    event: BalanceEvent | None


@dataclass(frozen=True, slots=True)
class SignupBonusOverview:
    """The setting of a product and what it has cost so far."""

    tokens: int
    daily_limit: int
    updated_at: datetime | None
    totals: SignupBonusTotals


@dataclass(frozen=True, slots=True)
class ReleasedSignupBonuses:
    """One released batch. Publish ``events`` only after the caller's commit."""

    released: int
    held: int
    events: Sequence[BalanceEvent]


class SignupBonusService:
    """Decides, pays out, holds and configures sign-up bonuses. Never commits."""

    def __init__(self, *, billing: BillingService, ops_event_bus: OpsEventBus) -> None:
        self._billing = billing
        self._ops = ops_event_bus

    async def current_tokens(self, product_id: str, *, session: AsyncSession) -> int:
        """What a user who verifies now gets; 0 means no bonus."""
        settings = await SignupBonusRepository(session).get_settings(product_id)
        return settings.tokens if settings is not None else 0

    async def grant(self, user: User, *, session: AsyncSession) -> GrantedSignupBonus | None:
        """Give ``user`` the product's current bonus, at most once per user and inbox.

        Safe to call again for the same user.

        Args:
            user: The user whose email was just verified.
            session: The transaction that verified it (caller commits).

        Returns:
            The bonus paid out, or ``None``: no bonus configured, already had one, or held
            because the daily limit is reached.

        Raises:
            ValueError: The user's email is not verified.
        """
        if user.email_verified_at is None:
            raise ValueError("a sign-up bonus needs a verified email")
        repo = SignupBonusRepository(session)
        settings = await repo.get_settings(user.product_id, for_update=True)
        if settings is None or settings.tokens == 0:
            return None

        # Read after the lock: the wait for it must not shift the window. The limit counts the
        # bonuses *earned* in the window, so releasing a backlog doesn't hold today's users.
        now = datetime.now(UTC)
        since = now - LIMIT_WINDOW
        paid = await repo.count_since(user.product_id, SignupBonusStatus.GRANTED, since)
        status = (
            SignupBonusStatus.GRANTED if paid < settings.daily_limit else SignupBonusStatus.HELD
        )
        first_held = status is SignupBonusStatus.HELD and not await repo.count_since(
            user.product_id, SignupBonusStatus.HELD, since
        )
        bonus_id = new_id()
        added = await repo.add(
            id=bonus_id,
            user_id=user.id,
            product_id=user.product_id,
            inbox_key=inbox_key(user.email),
            tokens=settings.tokens,
            status=status,
            now=now,
        )
        if not added:
            logger.info("signup_bonus.already_used", user_id=str(user.id))
            return None
        if status is SignupBonusStatus.HELD:
            logger.warning(
                "signup_bonus.held", user_id=str(user.id), daily_limit=settings.daily_limit
            )
            if first_held:
                # Best effort and before the commit, like the registration alert: a rollback
                # leaves at worst one alert too many.
                await self._ops.publish(
                    event_type=OpsEventType.SIGNUP_BONUS_HELD,
                    product_id=user.product_id,
                    payload=SignupBonusHeldOpsPayload(daily_limit=settings.daily_limit),
                )
            return None

        result = await self._pay(
            bonus_id, user.id, settings.tokens, user.product_id, session=session
        )
        return GrantedSignupBonus(tokens=settings.tokens, event=result.event)

    async def overview(self, product_id: str, *, session: AsyncSession) -> SignupBonusOverview:
        """The admin panel's view of a product."""
        repo = SignupBonusRepository(session)
        settings = await repo.get_settings(product_id)
        return SignupBonusOverview(
            tokens=settings.tokens if settings is not None else 0,
            daily_limit=settings.daily_limit if settings is not None else DEFAULT_DAILY_LIMIT,
            updated_at=settings.updated_at if settings is not None else None,
            totals=await repo.totals(product_id, since=datetime.now(UTC) - LIMIT_WINDOW),
        )

    async def configure(
        self,
        product_id: str,
        *,
        tokens: int | None,
        daily_limit: int | None,
        actor_id: UUID,
        session: AsyncSession,
    ) -> SignupBonusOverview:
        """Change the amount or the limit; ``None`` keeps a value. Audited when it changes."""
        repo = SignupBonusRepository(session)
        settings = await repo.lock_or_create_settings(
            product_id, default_daily_limit=DEFAULT_DAILY_LIMIT
        )
        old_tokens, old_limit = settings.tokens, settings.daily_limit
        new_tokens = old_tokens if tokens is None else tokens
        new_limit = old_limit if daily_limit is None else daily_limit
        if (new_tokens, new_limit) != (old_tokens, old_limit):
            settings.tokens = new_tokens
            settings.daily_limit = new_limit
            settings.updated_by = actor_id
            settings.updated_at = datetime.now(UTC)
            await session.flush()
            await self._audit(
                "signup_bonus.configure",
                {
                    "tokens": {"from": old_tokens, "to": new_tokens},
                    "daily_limit": {"from": old_limit, "to": new_limit},
                },
                product_id=product_id,
                actor_id=actor_id,
                session=session,
            )
            logger.info(
                "signup_bonus.configured",
                actor_id=str(actor_id),
                product_id=product_id,
                tokens=new_tokens,
                daily_limit=new_limit,
            )
        return await self.overview(product_id, session=session)

    async def release_held(
        self, product_id: str, *, actor_id: UUID, session: AsyncSession
    ) -> ReleasedSignupBonuses:
        """Pay out the oldest held bonuses, up to :data:`RELEASE_BATCH`, at their own amount."""
        repo = SignupBonusRepository(session)
        await repo.get_settings(product_id, for_update=True)
        bonuses = await repo.claim_held(product_id, limit=RELEASE_BATCH)
        events: list[BalanceEvent] = []
        if bonuses:
            await repo.mark_granted(bonuses, now=datetime.now(UTC))
            for bonus in bonuses:
                result = await self._pay(
                    bonus.id, bonus.user_id, bonus.tokens, product_id, session=session
                )
                if result.event is not None:
                    events.append(result.event)
            await self._audit(
                "signup_bonus.release",
                {"released": len(bonuses), "tokens": sum(bonus.tokens for bonus in bonuses)},
                product_id=product_id,
                actor_id=actor_id,
                session=session,
            )
            logger.info(
                "signup_bonus.released",
                actor_id=str(actor_id),
                product_id=product_id,
                released=len(bonuses),
            )
        totals = await repo.totals(product_id, since=datetime.now(UTC) - LIMIT_WINDOW)
        return ReleasedSignupBonuses(released=len(bonuses), held=totals.held, events=events)

    async def _pay(
        self, bonus_id: UUID, user_id: UUID, tokens: int, product_id: str, *, session: AsyncSession
    ) -> BillingResult:
        account = await self._billing.get_or_create_personal_account(
            user_id, session=session, product_id=product_id
        )
        return await self._billing.grant_signup_bonus(
            account.id, tokens, bonus_id=bonus_id, session=session, product_id=product_id
        )

    @staticmethod
    async def _audit(
        action: str,
        detail: dict[str, object],
        *,
        product_id: str,
        actor_id: UUID,
        session: AsyncSession,
    ) -> None:
        await AdminRepository(session).write_audit(
            AdminAuditLog(
                id=new_id(),
                actor_id=actor_id,
                target_user_id=None,
                product_id=product_id,
                action=action,
                detail=json.dumps(detail, sort_keys=True),
                source="api",
            )
        )
