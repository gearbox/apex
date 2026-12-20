"""Read-only Studio price response (``docs/contracts/studio-contract.md``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec

from src.core.enums import StudioRunKind

if TYPE_CHECKING:
    from src.studio.pricing import StudioPriceBook

__all__ = ["StudioPricesOut", "build_prices_out"]


class StudioPricesOut(msgspec.Struct, kw_only=True, omit_defaults=True):
    """Configured prices for the Studio features that are currently enabled."""

    runs: dict[StudioRunKind, int] | None = None
    chat_message: int | None = None
    memory_draft: int | None = None


def build_prices_out(
    prices: StudioPriceBook, *, runs_active: bool, chat_active: bool
) -> StudioPricesOut:
    """Build a response with disabled feature prices omitted."""
    return StudioPricesOut(
        runs={kind: prices.run(kind) for kind in StudioRunKind} if runs_active else None,
        chat_message=prices.chat_message() if chat_active else None,
        memory_draft=prices.memory_draft() if chat_active else None,
    )
