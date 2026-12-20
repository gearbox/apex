"""The promo request normalizes fields before it is stored, hashed or charged."""

from __future__ import annotations

from uuid import UUID

import msgspec
import pytest

from src.studio.errors import StudioDocumentInvalid
from src.studio.run_requests import PromoRunRequest, RunRequest, normalize_run_request
from src.studio.services.run import _request_hash

pytestmark = pytest.mark.unit


def _issues(request: PromoRunRequest) -> list[tuple[str, str]]:
    with pytest.raises(StudioDocumentInvalid) as caught:
        normalize_run_request(request)
    return [(issue.path, issue.code) for issue in caught.value.issues]


def test_fields_default_to_caption_and_story() -> None:
    request = msgspec.json.decode('{"kind":"promo"}', type=RunRequest)
    assert isinstance(request, PromoRunRequest)
    assert request.fields == ("caption", "story")


def test_fields_must_be_unique() -> None:
    assert _issues(PromoRunRequest(fields=("caption", "caption"))) == [
        ("fields[1]", "duplicate_field")
    ]


def test_fields_are_canonicalized_before_the_request_is_hashed() -> None:
    reverse_order = normalize_run_request(PromoRunRequest(fields=("story", "caption")))
    default_order = normalize_run_request(PromoRunRequest(fields=("caption", "story")))

    assert reverse_order.fields == ("caption", "story")
    assert _request_hash(UUID(int=1), reverse_order) == _request_hash(UUID(int=1), default_order)


def test_a_current_field_must_be_requested() -> None:
    assert _issues(PromoRunRequest(fields=("story",), current_caption="current copy")) == [
        ("current_caption", "field_not_requested")
    ]


def test_blank_current_text_is_rejected() -> None:
    assert _issues(PromoRunRequest(current_caption=" \n ")) == [
        ("current_caption", "empty_after_normalization")
    ]


@pytest.mark.parametrize(
    ("field", "value", "path"),
    [
        ("current_caption", "क़" * 71, "current_caption"),
        ("current_story", "क़" * 2001, "current_story"),
    ],
)
def test_nfc_expansion_is_rechecked_after_normalization(field: str, value: str, path: str) -> None:
    assert _issues(PromoRunRequest(**{field: value})) == [  # type: ignore[arg-type]
        (path, "too_long_after_normalization")
    ]


def test_optional_instruction_is_normalized_to_none_when_blank() -> None:
    normalized = normalize_run_request(PromoRunRequest(instruction=" \n "))
    assert normalized.instruction is None


def test_current_caption_and_story_use_the_track_patch_normalizers() -> None:
    normalized = normalize_run_request(
        PromoRunRequest(
            current_caption="  Café\nafter dark  ", current_story="  First line\r\nSecond line  "
        )
    )
    assert normalized.current_caption == "Café after dark"
    assert normalized.current_story == "First line\nSecond line"
