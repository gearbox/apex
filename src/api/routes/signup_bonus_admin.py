"""Admin management of the sign-up bonus of the current product."""

from __future__ import annotations

from typing import TYPE_CHECKING

from litestar import Controller, get, patch, post
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.status_codes import HTTP_200_OK, HTTP_400_BAD_REQUEST
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_billing_adjust_admin, get_current_admin_user
from src.api.schemas.signup_bonus import (
    PatchSignupBonusRequest,
    ReleaseSignupBonusesResponse,
    SignupBonusResponse,
)
from src.api.security import auth_guard
from src.api.services.event_bus import EventBus
from src.api.services.signup_bonus import SignupBonusOverview, SignupBonusService
from src.db.models import User

if TYPE_CHECKING:
    from collections.abc import Sequence


def _response(overview: SignupBonusOverview) -> SignupBonusResponse:
    return SignupBonusResponse(
        tokens=overview.tokens,
        daily_limit=overview.daily_limit,
        updated_at=overview.updated_at,
        granted_last_24h=overview.totals.granted_recently,
        granted_total=overview.totals.granted,
        granted_tokens_total=overview.totals.granted_tokens,
        held=overview.totals.held,
    )


class SignupBonusAdminController(Controller):
    """Any admin reads. Changing it hands out tokens, so writes need ``billing_adjust``."""

    path = "/v1/admin/signup-bonus"
    tags: Sequence[str] | None = ("Admin",)
    guards = [auth_guard]  # noqa: RUF012

    @get("/", dependencies={"admin_user": Provide(get_current_admin_user)})
    async def get_signup_bonus(
        self,
        admin_user: User,
        session: AsyncSession,
        product_id: str,
        signup_bonus_service: SignupBonusService,
    ) -> SignupBonusResponse:
        """The current amount and limit, and what has been granted so far."""
        del admin_user
        return _response(await signup_bonus_service.overview(product_id, session=session))

    @patch("/", dependencies={"admin_user": Provide(get_billing_adjust_admin)})
    async def update_signup_bonus(
        self,
        admin_user: User,
        data: PatchSignupBonusRequest,
        session: AsyncSession,
        product_id: str,
        signup_bonus_service: SignupBonusService,
    ) -> SignupBonusResponse:
        """Change the amount or the daily limit. Applies to the next verified email."""
        if data.tokens is None and data.daily_limit is None:
            raise HTTPException(
                status_code=HTTP_400_BAD_REQUEST,
                detail="At least one of tokens or daily_limit is required",
            )
        overview = await signup_bonus_service.configure(
            product_id,
            tokens=data.tokens,
            daily_limit=data.daily_limit,
            actor_id=admin_user.id,
            session=session,
        )
        await session.commit()
        return _response(overview)

    @post(
        "/release",
        status_code=HTTP_200_OK,
        dependencies={"admin_user": Provide(get_billing_adjust_admin)},
    )
    async def release_held_bonuses(
        self,
        admin_user: User,
        session: AsyncSession,
        product_id: str,
        signup_bonus_service: SignupBonusService,
        event_bus: EventBus,
    ) -> ReleaseSignupBonusesResponse:
        """Pay out one batch of held bonuses. Safe to repeat: each is paid once."""
        result = await signup_bonus_service.release_held(
            product_id, actor_id=admin_user.id, session=session
        )
        await session.commit()
        for event in result.events:
            await event_bus.publish_balance(event)
        return ReleaseSignupBonusesResponse(released=result.released, held=result.held)
