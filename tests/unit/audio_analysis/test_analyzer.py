"""C3: ``MusicalAnalyzer`` composes a tracker and a key estimator."""

from __future__ import annotations

import numpy as np
import pytest

from src.audio_analysis import (
    DecodedAudio,
    KrumhanslKeyEstimator,
    MusicalAnalyzer,
    NoBeatsFound,
    TrackedBeats,
)


class _Tracker:
    def __init__(
        self, name: str = "fake/v1", beats: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0)
    ) -> None:
        self._name = name
        self._beats = beats
        self.seen: list[DecodedAudio] = []

    @property
    def name(self) -> str:
        return self._name

    def track(self, audio: DecodedAudio) -> TrackedBeats:
        self.seen.append(audio)
        return TrackedBeats(beats_s=self._beats, downbeats_s=self._beats[::4])


class _Key:
    name = "key/fake"

    def estimate(self, audio: DecodedAudio) -> str | None:  # noqa: ARG002 - the protocol's name
        return "D minor"


def _audio() -> DecodedAudio:
    return DecodedAudio(np.zeros(22_050, dtype=np.float32), 22_050)


def test_it_composes_the_tracker_and_the_estimator() -> None:
    tracker = _Tracker()
    analyzer = MusicalAnalyzer(tracker, _Key())
    audio = _audio()

    result = analyzer.analyze(audio, duration_ms=5_000)

    assert result.analyzer == "fake/v1+key/fake"
    assert analyzer.name == "fake/v1+key/fake"
    assert result.analysis.key == "D minor"
    assert [beat.bar for beat in result.analysis.beats] == [1, 2, 3, 4]
    assert result.analysis.bpm == 120.0
    assert tracker.seen == [audio]


def test_the_real_key_estimator_gives_its_own_name() -> None:
    analyzer = MusicalAnalyzer(_Tracker("beat_this/final0"), KrumhanslKeyEstimator())

    assert analyzer.name == "beat_this/final0+key/kk-v1"


def test_a_tracker_with_no_beats_is_not_an_analysis() -> None:
    analyzer = MusicalAnalyzer(_Tracker(beats=()), _Key())

    with pytest.raises(NoBeatsFound):
        analyzer.analyze(_audio(), duration_ms=5_000)


def test_a_name_past_the_column_is_refused_at_construction() -> None:
    with pytest.raises(ValueError, match="64"):
        MusicalAnalyzer(_Tracker("x" * 60), _Key())


def test_a_name_of_exactly_the_limit_is_fine() -> None:
    tracker = _Tracker("x" * (64 - len("+key/fake")))

    assert len(MusicalAnalyzer(tracker, _Key()).name) == 64
