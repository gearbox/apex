"""Normalized analysis of a library audio asset, shared by its writers and readers."""

from msgspec import Struct


class AudioBeat(Struct, frozen=True, kw_only=True):
    t_ms: int
    bar: int


class AudioAnalysisSection(Struct, frozen=True, kw_only=True):
    start_ms: int
    end_ms: int
    label: str


class AudioAnalysis(Struct, frozen=True, kw_only=True):
    bpm: float | None
    time_signature: int | None
    key: str | None
    beats: tuple[AudioBeat, ...]
    sections: tuple[AudioAnalysisSection, ...]
    dropped_beats: int
    dropped_sections: int
    partial: bool
