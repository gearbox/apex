"""Read-only Studio price response (``docs/contracts/studio-contract.md``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypeAlias

import msgspec
from litestar.params import Parameter

from src.core.enums import StudioRunKind

if TYPE_CHECKING:
    from src.studio.pricing import StudioPriceBook

__all__ = ["ExpectedTokensQuery", "StudioPricesOut", "build_prices_out"]

# Litestar must receive a runtime Annotated object so it validates optional query values.
ExpectedTokensQuery: TypeAlias = Annotated[  # noqa: UP040
    int | None,
    Parameter(
        query="expected_tokens",
        ge=0,
        required=False,
        # Litestar emits no minimum from ge=0 for an optional integer query parameter.
        schema_extra={"minimum": 0},
        description="The price the user saw; a different current price is 409 quote_changed.",
    ),
]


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
