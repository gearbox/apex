"""The promo checks reuse track normalization and reject invented links."""

from __future__ import annotations

import pytest

from src.studio.promo.checks import check_promo
from src.studio.promo.context import PromoSnapshot
from src.studio.promo.drafts import PromoDraft

pytestmark = pytest.mark.unit


def _snapshot(**changes: object) -> PromoSnapshot:
    values: dict[str, object] = {
        "fields": ("caption", "story"),
        "language": "en",
        "plan": None,
        "lyrics": None,
        "current_caption": None,
        "current_story": None,
        "instruction": None,
    }
    return PromoSnapshot(**(values | changes))  # type: ignore[arg-type]


def _draft(caption: str = "A caption", story: str = "A story") -> PromoDraft:
    return PromoDraft(refusal=None, refusal_memories=[], caption=caption, story=story)


def test_a_caption_over_its_limit_is_rejected() -> None:
    checked = check_promo(_draft(caption="x" * 141), _snapshot())
    assert [(issue.path, issue.code) for issue in checked.issues] == [("caption", "too_long")]
    assert checked.caption is None


def test_a_story_that_grows_past_its_limit_under_nfc_is_rejected() -> None:
    checked = check_promo(_draft(story="क़" * 2001), _snapshot())
    assert [(issue.path, issue.code) for issue in checked.issues] == [("story", "too_long")]


@pytest.mark.parametrize(
    ("field", "caption", "story"),
    [("caption", " \n ", "A story"), ("story", "A caption", " \n ")],
)
def test_blank_text_is_rejected(field: str, caption: str, story: str) -> None:
    checked = check_promo(_draft(caption, story), _snapshot(fields=(field,)))
    assert [(issue.path, issue.code) for issue in checked.issues] == [
        (field, "empty_after_normalization")
    ]


def test_nul_is_rejected_after_normalization() -> None:
    checked = check_promo(_draft(caption="hello\x00world"), _snapshot())
    assert [(issue.path, issue.code) for issue in checked.issues] == [
        ("caption", "invalid_character")
    ]


def test_an_invented_url_is_rejected() -> None:
    checked = check_promo(_draft(caption="Listen at https://new.example"), _snapshot())
    assert [(issue.path, issue.code) for issue in checked.issues] == [
        ("caption", "url_not_in_source")
    ]


@pytest.mark.parametrize(
    ("starting", "instruction"),
    [("https://music.example", None), (None, "Keep https://music.example in the caption")],
)
def test_a_url_in_the_starting_text_or_instruction_is_allowed(
    starting: str | None, instruction: str | None
) -> None:
    snapshot = _snapshot(current_caption=starting, instruction=instruction)
    checked = check_promo(_draft(caption="Listen at https://music.example!"), snapshot)
    assert checked.issues == ()
    assert checked.caption == "Listen at https://music.example!"


def test_an_unrequested_field_is_ignored_and_a_frozen_field_is_kept_exactly() -> None:
    snapshot = _snapshot(fields=("caption",))
    checked = check_promo(
        _draft(caption="A changed caption", story="https://invented.example"),
        snapshot,
        {"caption": "  accepted exactly  "},
    )
    assert checked.caption == "  accepted exactly  "
    assert checked.story is None
    assert checked.issues == ()
