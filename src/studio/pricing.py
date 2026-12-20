"""Studio prices and the shared stale-quote check.

The studio depends on this small port rather than on the settings object that currently supplies
its prices. The API composition root builds the settings-backed value.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import structlog

from src.core.enums import StudioRunKind
from src.studio.errors import QuoteChanged

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ["FixedStudioPrices", "PriceSurface", "StudioPriceBook", "check_expected_price"]

logger = structlog.get_logger(__name__)


class PriceSurface(StrEnum):
    """Studio request surface that confirmed a price quote."""

    RUN = "run"
    CHAT_MESSAGE = "chat_message"
    MEMORY_DRAFT = "memory_draft"
    TAKES = "takes"
    FINAL_CUT = "final_cut"


@runtime_checkable
class StudioPriceBook(Protocol):
    """Prices of the three Studio jobs that do not have request-dependent quotes."""

    def run(self, kind: StudioRunKind) -> int:
        """Return the configured price for a planner run kind."""
        ...

    def chat_message(self) -> int:
        """Return the configured price for one chat message."""
        ...

    def memory_draft(self) -> int:
        """Return the configured price for one memory draft."""
        ...


@dataclass(frozen=True, slots=True)
class FixedStudioPrices:
    """Immutable prices copied from the active settings at a composition boundary."""

    runs: Mapping[StudioRunKind, int]
    chat_message_tokens: int
    memory_draft_tokens: int

    def __post_init__(self) -> None:
        missing = set(StudioRunKind) - set(self.runs)
        if missing:
            raise ValueError(
                f"studio prices miss run kinds: {sorted(kind.value for kind in missing)}"
            )
        all_prices = (*self.runs.values(), self.chat_message_tokens, self.memory_draft_tokens)
        if min(all_prices) < 0:
            raise ValueError("studio prices must not be negative")
        object.__setattr__(self, "runs", MappingProxyType(dict(self.runs)))

    def run(self, kind: StudioRunKind) -> int:
        """Return the configured price for a planner run kind."""
        return self.runs[kind]

    def chat_message(self) -> int:
        """Return the configured price for one chat message."""
        return self.chat_message_tokens

    def memory_draft(self) -> int:
        """Return the configured price for one memory draft."""
        return self.memory_draft_tokens


def check_expected_price(
    expected: int | None,
    actual: int,
    *,
    surface: PriceSurface,
    kind: StudioRunKind | None = None,
) -> None:
    """Raise ``QuoteChanged(actual)`` after one info log when the caller confirmed another price."""
    if expected is None or expected == actual:
        return
    logger.info(
        "studio.price.quote_changed",
        surface=surface.value,
        expected=expected,
        actual=actual,
        **({"kind": kind.value} if kind is not None else {}),
    )
    raise QuoteChanged(actual)
