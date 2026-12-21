"""The Studio's settings-backed price port and shared stale-price check."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from src.core.config import Settings
from src.core.enums import StudioRunKind
from src.studio.errors import QuoteChanged
from src.studio.pricing import FixedStudioPrices, PriceSurface, check_expected_price
from tests.studio_support import make_prices

if TYPE_CHECKING:
    from collections.abc import Mapping

pytestmark = pytest.mark.unit


def test_fixed_prices_require_every_run_kind() -> None:
    runs: dict[StudioRunKind, int] = dict.fromkeys(StudioRunKind, 1)
    runs.pop(StudioRunKind.PLAN)

    with pytest.raises(ValueError, match=r"miss run kinds: \['plan'\]"):
        FixedStudioPrices(runs=runs, chat_message_tokens=1, memory_draft_tokens=1)


@pytest.mark.parametrize(
    ("runs", "chat_message", "memory_draft"),
    [
        (dict.fromkeys(StudioRunKind, -1), 1, 1),
        (dict.fromkeys(StudioRunKind, 1), -1, 1),
        (dict.fromkeys(StudioRunKind, 1), 1, -1),
    ],
)
def test_fixed_prices_reject_negative_values(
    runs: Mapping[StudioRunKind, int], chat_message: int, memory_draft: int
) -> None:
    with pytest.raises(ValueError, match="must not be negative"):
        FixedStudioPrices(
            runs=runs,
            chat_message_tokens=chat_message,
            memory_draft_tokens=memory_draft,
        )


def test_fixed_prices_copy_and_freeze_the_run_mapping() -> None:
    runs = dict.fromkeys(StudioRunKind, 1)
    prices = FixedStudioPrices(runs=runs, chat_message_tokens=2, memory_draft_tokens=3)
    runs[StudioRunKind.PLAN] = 9

    assert prices.run(StudioRunKind.PLAN) == 1
    with pytest.raises(TypeError):
        prices.runs[StudioRunKind.PLAN] = 9  # type: ignore[index]


def test_prices_from_settings_maps_every_configured_value() -> None:
    configured = {kind: index for index, kind in enumerate(StudioRunKind)}
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        jwt_secret_key="x" * 40,
        studio_run_prices=configured,
        studio_chat_message_price=7,
        studio_memory_draft_price=8,
    )  # type: ignore[call-arg]
    from src.api.dependencies.common import prices_from_settings

    prices = prices_from_settings(settings)
    assert {kind: prices.run(kind) for kind in StudioRunKind} == configured
    assert prices.chat_message() == 7
    assert prices.memory_draft() == 8


@pytest.mark.parametrize("expected", [None, 3])
def test_matching_or_missing_expected_price_passes(expected: int | None) -> None:
    with capture_logs() as logs:
        check_expected_price(expected, 3, surface=PriceSurface.RUN)

    assert logs == []


@pytest.mark.parametrize(
    ("surface", "kind"),
    [(PriceSurface.RUN, StudioRunKind.PLAN), (PriceSurface.CHAT_MESSAGE, None)],
)
def test_stale_expected_price_logs_once_and_raises_quote_changed(
    surface: PriceSurface, kind: StudioRunKind | None
) -> None:
    with capture_logs() as logs, pytest.raises(QuoteChanged) as caught:
        check_expected_price(2, 3, surface=surface, kind=kind)

    assert caught.value.detail == {"total_tokens": 3}
    assert len(logs) == 1
    entry = logs[0]
    assert entry["event"] == "studio.price.quote_changed"
    assert entry["log_level"] == "info"
    assert entry["surface"] == surface.value
    assert entry["expected"] == 2
    assert entry["actual"] == 3
    expected_keys = {"event", "log_level", "surface", "expected", "actual"}
    if kind is not None:
        assert entry["kind"] == kind.value
        expected_keys.add("kind")
    else:
        assert "kind" not in entry
    assert set(entry) == expected_keys


def test_test_prices_default_to_one_and_allow_overrides() -> None:
    prices = make_prices(plan=0, chat_message=2, memory_draft=3)
    assert prices.run(StudioRunKind.PLAN) == 0
    assert prices.run(StudioRunKind.LYRICS) == 1
    assert prices.chat_message() == 2
    assert prices.memory_draft() == 3
