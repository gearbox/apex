"""The prices response leaves disabled Studio features out of its encoded shape."""

from __future__ import annotations

import msgspec
import pytest

from src.api.schemas.studio_prices import build_prices_out
from src.core.enums import StudioRunKind
from tests.studio_support import make_prices

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("runs_active", "chat_active", "expected_keys"),
    [
        (True, True, {"runs", "chat_message", "memory_draft"}),
        (True, False, {"runs"}),
        (False, True, {"chat_message", "memory_draft"}),
        (False, False, set()),
    ],
)
def test_build_prices_out_omits_disabled_parts(
    runs_active: bool, chat_active: bool, expected_keys: set[str]
) -> None:
    encoded = msgspec.json.decode(
        msgspec.json.encode(
            build_prices_out(make_prices(plan=2), runs_active=runs_active, chat_active=chat_active)
        )
    )

    assert set(encoded) == expected_keys
    assert (
        "null"
        not in msgspec.json.encode(
            build_prices_out(make_prices(), runs_active=runs_active, chat_active=chat_active)
        ).decode()
    )
    if runs_active:
        assert set(encoded["runs"]) == {kind.value for kind in StudioRunKind}
        assert encoded["runs"][StudioRunKind.PLAN.value] == 2
    if chat_active:
        assert encoded["chat_message"] == 1
        assert encoded["memory_draft"] == 1
