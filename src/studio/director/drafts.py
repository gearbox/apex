"""Strict director output. Every shot ends at a server-provided local key."""

from msgspec import Struct


class CastDraft(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    member: str
    look: str | None


class ShotDraft(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    until: str
    description: str
    camera: str | None
    cast: tuple[CastDraft, ...]


class SceneDraft(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    title: str
    setting: str
    section: str | None
    shots: tuple[ShotDraft, ...]


class StoryboardDraft(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    refusal: str | None
    style: str
    scenes: tuple[SceneDraft, ...]


class ShotPromptDraft(Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The model's rewrite of one shot's video prompt: a refusal, or the prompt."""

    refusal: str | None
    prompt: str
