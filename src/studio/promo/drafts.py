"""Strict model reply shape for the promo graph."""

from msgspec import Struct

from src.studio.planner.drafts import DraftRefusal

__all__ = ["PromoDraft"]


class PromoDraft(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """A caption/story reply; empty strings stand for fields that were not requested."""

    refusal: DraftRefusal | None
    refusal_memories: list[str]
    caption: str
    story: str
