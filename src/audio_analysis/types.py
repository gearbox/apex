"""Value types of the analysis pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import numpy as np
    import numpy.typing as npt

    from src.core.audio_analysis import AudioAnalysis

__all__ = [
    "DECODE_SAMPLE_RATE",
    "DecodedAudio",
    "MusicalResult",
    "NoBeatsFound",
    "TrackedBeats",
]

DECODE_SAMPLE_RATE: Final = 22_050
"""The one rate audio is decoded at. Beat trackers and the key estimator are written for it."""


@dataclass(frozen=True, slots=True)
class DecodedAudio:
    """Mono PCM, as ``float32`` in ``[-1, 1]``."""

    samples: npt.NDArray[np.float32]
    sample_rate: int

    @property
    def duration_s(self) -> float:
        return len(self.samples) / self.sample_rate


@dataclass(frozen=True, slots=True)
class TrackedBeats:
    """What a beat tracker found, in seconds from the start. Not yet cleaned up."""

    beats_s: tuple[float, ...]
    downbeats_s: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class MusicalResult:
    """An analysis and the analyzer that made it (``"<beats>+<key>"``)."""

    analysis: AudioAnalysis
    analyzer: str


class NoBeatsFound(Exception):
    """The tracker found no usable beat: nothing is stored."""
