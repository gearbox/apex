"""What the pipeline needs from a beat tracker and a key estimator."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from src.audio_analysis.types import DecodedAudio, TrackedBeats

__all__ = ["BeatTracker", "KeyEstimator"]


class BeatTracker(Protocol):
    """Finds beats and downbeats. May be slow: the caller runs it in a worker thread."""

    @property
    def name(self) -> str:
        """Names the tracker and its model, e.g. ``beat_this/final0``."""
        ...

    def track(self, audio: DecodedAudio) -> TrackedBeats:
        """Beat and downbeat times in seconds."""
        ...


class KeyEstimator(Protocol):
    """Names the musical key, or declines."""

    @property
    def name(self) -> str:
        """Names the estimator and its version, e.g. ``key/kk-v1``."""
        ...

    def estimate(self, audio: DecodedAudio) -> str | None:
        """``"<tonic> major|minor"``, or ``None`` when there is no clear key."""
        ...
