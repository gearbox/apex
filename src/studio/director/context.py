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
