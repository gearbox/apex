"""The one mapping from Suno song options into plan prefill options."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.schemas.studio import SunoControlsIn, SunoPlanOptionsIn

if TYPE_CHECKING:
    from src.integrations.suno.port import SunoSongOptions


def plan_options_from_song(options: SunoSongOptions) -> SunoPlanOptionsIn | None:
    """Map the options Suno returns to plan options; omit Max Mode and unavailable voice data."""
    controls = SunoControlsIn(
        weirdness=options.weirdness,
        style_influence=options.style_influence,
        variety=options.variety,
    )
    if options.model is None and all(
        value is None for value in (controls.weirdness, controls.style_influence, controls.variety)
    ):
        return None
    return SunoPlanOptionsIn(model=options.model, controls=controls)
