"""The docs name everything shot takes put on the wire or in the environment (S4b)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from src.core.config import Settings
from src.core.enums import StudioRunKind, StudioTakeErrorCode, StudioTakeMode, StudioTakeStatus
from src.studio import errors

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
CONTRACT = (ROOT / "docs/contracts/studio-contract.md").read_text()
SECTION_20 = CONTRACT[CONTRACT.index("## 20. Shots and takes") :]
SECTION_11 = CONTRACT[
    CONTRACT.index("## 11. Planner runs") : CONTRACT.index("## 12. Artist memories")
]

_TAKE_ERRORS = (
    errors.ShotNotFound,
    errors.TakeNotFound,
    errors.QuoteChanged,
    errors.TakesQueueFull,
    errors.ShotTakeLimit,
    errors.ShotPromptTooLong,
    errors.TakeNotReady,
    errors.TakeExpired,
    errors.TakeIsPicked,
    errors.TakeInProgress,
    errors.TakesInProgress,
)


@pytest.mark.parametrize("code", [code.value for code in StudioTakeErrorCode])
def test_every_take_error_code_is_in_the_contract(code: str) -> None:
    assert f"`{code}`" in SECTION_20


@pytest.mark.parametrize("error", _TAKE_ERRORS, ids=lambda e: e.__name__)
def test_every_take_request_error_is_in_the_contract(error: type[errors.StudioError]) -> None:
    assert f"`{error.code}`" in SECTION_20


def test_the_storyboard_delete_guard_is_documented_with_its_siblings() -> None:
    assert "`storyboard_in_use_by_run`" in CONTRACT


@pytest.mark.parametrize(
    "route",
    [
        "/v1/studio/storyboards/{storyboard_id}/takes/quote",
        "/v1/studio/storyboards/{storyboard_id}/takes",
        "/v1/studio/storyboards/{storyboard_id}/shots",
        "/v1/studio/takes/{take_id}",
        "/v1/studio/audio/{audio_id}/shots/{shot_id}/pick",
    ],
)
def test_every_route_is_in_the_contract(route: str) -> None:
    assert route in SECTION_20


def test_the_statuses_and_modes_are_named() -> None:
    for member in (*StudioTakeStatus, *StudioTakeMode):
        assert member.value in SECTION_20


def test_the_event_and_the_run_kind_are_documented() -> None:
    assert "studio.take.updated" in SECTION_20
    assert f"`{StudioRunKind.SHOT_PROMPT.value}`" in SECTION_11
    assert "result_text" in SECTION_11
    assert "shot_prompt_invalid" in SECTION_11


_SETTINGS = sorted(
    name.upper()
    for name in Settings.model_fields
    if name.startswith(("studio_take_", "studio_takes_"))
)


def test_the_take_settings_exist() -> None:
    assert len(_SETTINGS) == 8


@pytest.mark.parametrize("name", _SETTINGS)
def test_every_take_setting_is_documented_and_templated(name: str) -> None:
    configuration = (ROOT / "docs/CONFIGURATION.md").read_text()
    template = (ROOT / ".env.example").read_text()
    assert re.search(rf"^\| `{name}` \|", configuration, re.MULTILINE), name
    assert re.search(rf"^{name}=", template, re.MULTILINE), name
