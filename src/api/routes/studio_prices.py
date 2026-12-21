"""Read-only prices for the Studio's enabled paid features."""

from __future__ import annotations

from typing import TYPE_CHECKING

from litestar import Controller, get
from litestar.datastructures import CacheControlHeader

from src.api.schemas.studio_prices import StudioPricesOut, build_prices_out
from src.api.security import auth_guard
from src.api.security.studio import studio_feature_guard
from src.core.config import Settings
from src.studio.pricing import StudioPriceBook

if TYPE_CHECKING:
    from collections.abc import Sequence


class StudioPricesController(Controller):
    """Configured prices for planner runs, chat messages and memory drafts."""

    path = "/v1/studio"
    tags: Sequence[str] | None = ("Studio",)
    guards = [studio_feature_guard, auth_guard]  # noqa: RUF012

    @get("/prices", cache_control=CacheControlHeader(private=True, max_age=300))
    async def get_prices(
        self, settings: Settings, studio_price_book: StudioPriceBook
    ) -> StudioPricesOut:
        """Return enabled Studio prices for the current authenticated caller."""
        return build_prices_out(
            studio_price_book,
            runs_active=settings.studio_runs_active,
            chat_active=settings.studio_chat_active,
        )


__all__ = ["StudioPricesController"]
