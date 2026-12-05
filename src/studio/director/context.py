"""Text and cut data frozen at claim time for the director prompt."""

from __future__ import annotations

from uuid import UUID

from msgspec import Struct

from src.core.enums import AudioAnalysisSource
from src.studio.storyboard import AspectRatio


class CastLookSnapshot(Struct, frozen=True, kw_only=True):
    id: UUID
    key: str
    name: str
    reference_labels: tuple[str, ...]


class CastSnapshot(Struct, frozen=True, kw_only=True):
    id: UUID
    key: str
    name: str
    description: str | None
    appearance: str | None
    looks: tuple[CastLookSnapshot, ...]
    reference_labels: tuple[str, ...]


class AnalysisSummary(Struct, frozen=True, kw_only=True):
    source: AudioAnalysisSource
    bpm: float | None
    time_signature: int | None
    key: str | None
    section_labels: tuple[str, ...]
    downbeat_count: int


class TimedLyricSnapshot(Struct, frozen=True, kw_only=True):
    text: str
    cut: str
    start_ms: int
    end_ms: int


class DirectorSnapshot(Struct, frozen=True, kw_only=True):
    brief: str
    aspect_ratio: AspectRatio
    parent_id: UUID | None
    plan_text: str
    lyrics: tuple[TimedLyricSnapshot, ...]


class ShotCastLine(Struct, frozen=True, kw_only=True):
    """One cast member of a shot as the rewrite sees them."""

    name: str
    appearance: str | None
    look: str | None
    """The name of the look the shot names for them (the model never sees ids)."""
    images: str | None
    """The image names the base prompt gives them (``Image 1-3``), or ``None`` without references."""


class ShotLyricLine(Struct, frozen=True, kw_only=True):
    text: str
    start_ms: int
    end_ms: int


class ShotPromptSnapshot(Struct, frozen=True, kw_only=True):
    """What the shot-prompt run was shown, frozen at claim. Holds user text: never logged."""

    storyboard_id: UUID
    shot_id: UUID
    aspect_ratio: AspectRatio
    style: str | None
    scene_title: str
    setting: str | None
    description: str
    camera: str | None
    start_ms: int
    end_ms: int
    cast: tuple[ShotCastLine, ...]
    lyrics: tuple[ShotLyricLine, ...]
    """The lyric lines whose time overlaps the shot (at most a dozen)."""
    template: str
    """The server's template prompt for the shot."""
    current: str | None
    """The prompt the user had edited, if the request carried one."""
    instruction: str | None
