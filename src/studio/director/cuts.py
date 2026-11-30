"""Build the deterministic menu of server-owned cut points."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from msgspec import Struct

if TYPE_CHECKING:
    from src.core.audio_analysis import AudioAnalysis
    from src.studio.documents import LyricsDocument, PlanDocument
    from src.studio.timeline import TimelineDocument

CUT_MERGE_MS: Final = 150
CUT_MENU_MAX: Final = 400


class CutPoint(Struct, frozen=True, kw_only=True):
    key: str
    t_ms: int
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CutMenu:
    points: tuple[CutPoint, ...]
    line_keys: dict[int, str]
    thinned: int


@dataclass(slots=True)
class _Candidate:
    t_ms: int
    reasons: list[str] = field(default_factory=list)
    anchored: bool = False
    line_starts: list[int] = field(default_factory=list)

    @property
    def downbeat_only(self) -> bool:
        return self.reasons == ["downbeat"]

    def merge(self, other: _Candidate) -> None:
        self.reasons.extend(reason for reason in other.reasons if reason not in self.reasons)
        self.line_starts.extend(other.line_starts)
        if other.anchored:
            self.t_ms = other.t_ms
            self.anchored = True


def _merge(candidates: list[_Candidate]) -> list[_Candidate]:
    merged: list[_Candidate] = []
    for candidate in sorted(candidates, key=lambda point: point.t_ms):
        if merged:
            prior = merged[-1]
            distance = candidate.t_ms - prior.t_ms
            if distance == 0 or (
                distance < CUT_MERGE_MS and not (prior.anchored and candidate.anchored)
            ):
                prior.merge(candidate)
                continue
        merged.append(candidate)
    return merged


def _thin(points: list[_Candidate]) -> list[_Candidate]:
    """Thin only downbeat-only candidates. Retain all mandatory points even above the cap."""
    downbeats = sum(point.downbeat_only for point in points)
    available = max(0, CUT_MENU_MAX - (len(points) - downbeats))
    if downbeats <= available:
        return points
    if not available:
        return [point for point in points if not point.downbeat_only]
    stride = (downbeats + available - 1) // available
    retained: list[_Candidate] = []
    index = 0
    for point in points:
        if not point.downbeat_only:
            retained.append(point)
            continue
        if index % stride == 0:
            retained.append(point)
        index += 1
    return retained


def prepare_cut_menu(
    timeline: TimelineDocument,
    plan: PlanDocument,
    lyrics: LyricsDocument | None,
    analysis: AudioAnalysis | None,
    duration_ms: int,
) -> CutMenu:
    sections = {section.id: section.label or section.kind.value for section in plan.sections}
    candidates = [_Candidate(0, ["start"], anchored=True)]
    candidates.extend(
        _Candidate(span.start_ms, [f"section:{sections[span.section_id]}"], anchored=True)
        for span in timeline.sections
    )
    if lyrics is not None:
        candidates.extend(
            _Candidate(span.start_ms, ["line"], line_starts=[span.start_ms])
            for span in timeline.lines
        )
    if analysis is not None:
        candidates.extend(
            _Candidate(beat.t_ms, ["downbeat"]) for beat in analysis.beats if beat.bar == 1
        )
        candidates.extend(
            _Candidate(section.start_ms, [f"analysis_section:{section.label}"])
            for section in analysis.sections
        )
    candidates.append(_Candidate(duration_ms, ["end"], anchored=True))

    merged = _merge(candidates)
    kept = _thin(merged)
    points = tuple(
        CutPoint(key=f"c{index}", t_ms=point.t_ms, reasons=tuple(point.reasons))
        for index, point in enumerate(kept)
    )
    line_keys = {
        start: cut.key
        for point, cut in zip(kept, points, strict=True)
        for start in point.line_starts
    }
    return CutMenu(points, line_keys, len(merged) - len(kept))


def build_cut_menu(
    timeline: TimelineDocument,
    plan: PlanDocument,
    lyrics: LyricsDocument | None,
    analysis: AudioAnalysis | None,
    duration_ms: int,
) -> tuple[CutPoint, ...]:
    return prepare_cut_menu(timeline, plan, lyrics, analysis, duration_ms).points
