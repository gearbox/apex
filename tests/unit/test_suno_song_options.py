"""Mapping from a Suno song's returned options into a plan prefill."""

from __future__ import annotations

import pytest

from src.api.services.suno_song_options import plan_options_from_song
from src.integrations.suno.port import SunoSongOptions

pytestmark = pytest.mark.unit


def _options(**overrides: object) -> SunoSongOptions:
    fields: dict[str, object] = {
        "model": None,
        "weirdness": None,
        "style_influence": None,
        "variety": None,
        "max_mode": False,
    }
    fields.update(overrides)
    return SunoSongOptions(**fields)  # type: ignore[arg-type]


def test_maps_model_and_controls_but_never_max_mode() -> None:
    mapped = plan_options_from_song(
        _options(model="v6-wild", weirdness=0.63, style_influence=0.86, variety=1, max_mode=True)
    )
    assert mapped is not None
    assert mapped.model == "v6-wild"
    assert mapped.vocal_gender is None
    assert (
        mapped.controls.weirdness,
        mapped.controls.style_influence,
        mapped.controls.variety,
    ) == (
        0.63,
        0.86,
        1,
    )


@pytest.mark.parametrize("options", [_options(), _options(max_mode=True)])
def test_no_importable_options_maps_to_none(options: SunoSongOptions) -> None:
    assert plan_options_from_song(options) is None


def test_a_song_without_variety_keeps_the_other_controls() -> None:
    mapped = plan_options_from_song(_options(model="v6", weirdness=0.63, style_influence=0.89))
    assert mapped is not None
    assert mapped.controls.variety is None
