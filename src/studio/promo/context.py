"""The frozen plan, lyrics and text context a promo run may use."""

from __future__ import annotations

from msgspec import Struct

from src.studio.documents import LyricsDocument, PlanDocument
from src.studio.run_requests import PromoField

__all__ = ["PromoSnapshot"]


class PromoSnapshot(Struct, frozen=True, kw_only=True):
    """The fields and starting copy frozen for one promo run."""

    fields: tuple[PromoField, ...]
    language: str
    plan: PlanDocument | None
    lyrics: LyricsDocument | None
    current_caption: str | None
    current_story: str | None
    instruction: str | None
