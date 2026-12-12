"""Deterministic Suno creation arguments shared by its transport adapter."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.integrations.suno.port import SunoCreateBody

__all__ = ["creation_arguments"]


def creation_arguments(body: SunoCreateBody) -> dict[str, object]:
    """Return the tool arguments in a fixed order, omitting every ``None`` field."""
    controls: dict[str, object] = {}
    if body.controls is not None:
        controls = {
            name: value
            for name, value in (
                ("style_influence", body.controls.style_influence),
                ("weirdness", body.controls.weirdness),
                ("variety", body.controls.variety),
            )
            if value is not None
        }
    fields: tuple[tuple[str, object], ...] = (
        ("title", body.title),
        ("style", body.style),
        ("negative_style", body.negative_style),
        ("lyrics", body.lyrics),
        ("instrumental", body.instrumental),
        ("model", body.model),
        ("vocal_gender", body.vocal_gender),
        ("voice_id", body.voice_id),
        ("controls", controls or None),
    )
    return {name: value for name, value in fields if value is not None}
