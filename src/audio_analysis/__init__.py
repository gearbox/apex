"""Musical analysis of decoded audio: beats, bar positions, tempo, meter and key.

A pure bounded context (no database, no HTTP, no PyTorch). Callers hand it decoded audio and get an
:class:`~src.core.audio_analysis.AudioAnalysis` back; the beat tracker itself is a port a later
adapter implements. See ``src/audio_analysis/CLAUDE.md`` for the boundary rules.
"""

from src.audio_analysis.analyzer import MusicalAnalyzer
from src.audio_analysis.assembly import assemble_musical
from src.audio_analysis.key import KrumhanslKeyEstimator
from src.audio_analysis.ports import BeatTracker, KeyEstimator
from src.audio_analysis.types import (
    DECODE_SAMPLE_RATE,
    DecodedAudio,
    MusicalResult,
    NoBeatsFound,
    TrackedBeats,
)

__all__ = [
    "DECODE_SAMPLE_RATE",
    "BeatTracker",
    "DecodedAudio",
    "KeyEstimator",
    "KrumhanslKeyEstimator",
    "MusicalAnalyzer",
    "MusicalResult",
    "NoBeatsFound",
    "TrackedBeats",
    "assemble_musical",
]
