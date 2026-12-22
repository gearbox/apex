"""Compose a beat tracker and a key estimator into one musical analysis."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from src.audio_analysis.assembly import assemble_musical
from src.audio_analysis.types import MusicalResult

if TYPE_CHECKING:
    from src.audio_analysis.ports import BeatTracker, KeyEstimator
    from src.audio_analysis.types import DecodedAudio

__all__ = ["ANALYZER_NAME_MAX", "MusicalAnalyzer"]

ANALYZER_NAME_MAX: Final = 64
"""``library_audio_analyses.analyzer`` is ``VARCHAR(64)``."""


class MusicalAnalyzer:
    """Beats, bar positions, tempo, meter and key. Mastering would be another kind with its own
    analyzer, not more fields here."""

    def __init__(self, beats: BeatTracker, key: KeyEstimator) -> None:
        """
        Args:
            beats: The beat tracker.
            key: The key estimator.

        Raises:
            ValueError: ``"<beats>+<key>"`` is longer than the stored column.
        """
        name = f"{beats.name}+{key.name}"
        if len(name) > ANALYZER_NAME_MAX:
            raise ValueError(f"the analyzer name is longer than {ANALYZER_NAME_MAX} characters")
        self._beats = beats
        self._key = key
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def analyze(self, audio: DecodedAudio, duration_ms: int) -> MusicalResult:
        """Analyze decoded audio. CPU-bound: run it in a worker thread.

        Raises:
            NoBeatsFound: The tracker found no usable beat.
        """
        tracked = self._beats.track(audio)
        key = self._key.estimate(audio)
        return MusicalResult(
            analysis=assemble_musical(tracked, key, duration_ms), analyzer=self._name
        )
