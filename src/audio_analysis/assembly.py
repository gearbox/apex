"""Turn a tracker's raw beats into the stored :class:`AudioAnalysis` (pure).

Beats are cleaned first (milliseconds, in range, strictly increasing), then each downbeat is
snapped onto a kept beat, and bar positions, meter and tempo come from that. A bar position of
``0`` means "unknown": a beat before the first downbeat, or any beat when there is no downbeat.
A downbeat is exactly ``bar == 1``.
"""

from __future__ import annotations

import itertools
import math
import statistics
from bisect import bisect_left
from collections import Counter
from typing import TYPE_CHECKING, Final

from src.audio_analysis.types import NoBeatsFound
from src.core.audio_analysis import AudioAnalysis, AudioBeat

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.audio_analysis.types import TrackedBeats

__all__ = ["DOWNBEAT_SNAP_MS", "assemble_musical"]

DOWNBEAT_SNAP_MS: Final = 70
"""A downbeat further than this from every kept beat is ignored."""
_MIN_METER: Final = 1
_MAX_METER: Final = 16
_MAX_BPM: Final = 9999.99
"""``library_audio_analyses.bpm`` is ``NUMERIC(6, 2)``."""


def _to_ms(seconds: float) -> int | None:
    milliseconds = seconds * 1000
    return round(milliseconds) if math.isfinite(milliseconds) else None


def _clean_beats(beats_s: Sequence[float], duration_ms: int) -> tuple[list[int], int]:
    """Beats in whole ms inside ``[0, duration_ms]`` and strictly increasing; and how many were
    dropped."""
    kept: list[int] = []
    for seconds in beats_s:
        time = _to_ms(seconds)
        if time is not None and 0 <= time <= duration_ms and (not kept or time > kept[-1]):
            kept.append(time)
    return kept, len(beats_s) - len(kept)


def _nearest_beat(beats: Sequence[int], time: int) -> int:
    """The index of the beat closest to ``time``; the earlier one on a tie."""
    after = bisect_left(beats, time)
    return min(
        (index for index in (after - 1, after) if 0 <= index < len(beats)),
        key=lambda index: (abs(beats[index] - time), index),
    )


def _snap_downbeats(downbeats_s: Sequence[float], beats: Sequence[int]) -> list[int]:
    """Indexes of the beats the downbeats fall on, ascending and without repeats."""
    snapped: set[int] = set()
    for seconds in downbeats_s:
        time = _to_ms(seconds)
        if time is None:
            continue
        nearest = _nearest_beat(beats, time)
        if abs(beats[nearest] - time) <= DOWNBEAT_SNAP_MS:
            snapped.add(nearest)
    return sorted(snapped)


def _bar_positions(count: int, downbeats: Sequence[int]) -> list[int]:
    """``1`` on a downbeat and then counting up with no wrap; ``0`` before the first one."""
    bars = [0] * count
    start = set(downbeats)
    position = 0
    for index in range(count):
        if index in start:
            position = 1
        elif position:
            position += 1
        bars[index] = position
    return bars


def _time_signature(downbeats: Sequence[int]) -> int | None:
    """The commonest number of beats between two downbeats (a tie takes the smaller)."""
    if len(downbeats) < 2:
        return None
    gaps = Counter(later - earlier for earlier, later in itertools.pairwise(downbeats))
    top = max(gaps.values())
    meter = min(gap for gap, seen in gaps.items() if seen == top)
    return meter if _MIN_METER <= meter <= _MAX_METER else None


def _bpm(beats: Sequence[int]) -> float | None:
    if len(beats) < 2:
        return None
    interval_ms = statistics.median(later - earlier for earlier, later in itertools.pairwise(beats))
    bpm = round(60_000 / interval_ms, 2)
    return bpm if 0 < bpm <= _MAX_BPM else None


def assemble_musical(tracked: TrackedBeats, key: str | None, duration_ms: int) -> AudioAnalysis:
    """Build the analysis from a tracker's output.

    Args:
        tracked: Beat and downbeat times in seconds.
        key: The estimated key, or ``None``.
        duration_ms: The audio's duration; a beat past it is dropped.

    Returns:
        The analysis. ``sections`` is empty, and ``partial`` is true when no downbeat was found.

    Raises:
        NoBeatsFound: No beat is left after cleaning.
    """
    beats, dropped = _clean_beats(tracked.beats_s, duration_ms)
    if not beats:
        raise NoBeatsFound
    downbeats = _snap_downbeats(tracked.downbeats_s, beats)
    bars = _bar_positions(len(beats), downbeats)
    return AudioAnalysis(
        bpm=_bpm(beats),
        time_signature=_time_signature(downbeats),
        key=key,
        beats=tuple(AudioBeat(t_ms=time, bar=bar) for time, bar in zip(beats, bars, strict=True)),
        sections=(),
        dropped_beats=dropped,
        dropped_sections=0,
        partial=not downbeats,
    )
