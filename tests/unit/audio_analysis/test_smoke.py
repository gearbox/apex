"""Measurements and exit status of the analyzer image smoke command."""

from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass
from unittest.mock import Mock

import numpy as np
import pytest

from src.audio_analysis import DECODE_SAMPLE_RATE, DecodedAudio, TrackedBeats
from src.audio_analysis import beat_this_tracker as tracker_module
from src.audio_analysis import smoke as smoke_module
from src.audio_analysis.smoke import evaluate, main, synthesize_click_track

pytestmark = pytest.mark.unit


@dataclass(frozen=True)
class _FakeTracker:
    name: str
    tracked: TrackedBeats

    def track(self, audio: DecodedAudio) -> TrackedBeats:
        _ = audio
        return self.tracked


def _times(start: float, stop: float, step: float) -> tuple[float, ...]:
    count = math.ceil((stop - start) / step)
    return tuple(start + index * step for index in range(count))


def _perfect_tracker(seconds: int = 8) -> _FakeTracker:
    expected = _times(0.5, seconds, 0.5)
    downbeats = expected[::4]
    return _FakeTracker("fake/perfect", TrackedBeats(expected, downbeats))


def test_click_track_places_120_bpm_pulses_and_accents_every_fourth() -> None:
    audio = synthesize_click_track(5)
    mask = np.concatenate(([0], (audio.samples != 0).astype(np.int8), [0]))
    starts = np.flatnonzero(np.diff(mask) == 1)
    expected = np.rint(np.arange(0.5, 5, 0.5) * DECODE_SAMPLE_RATE).astype(np.int64)
    energies = [
        float(np.mean(audio.samples[start : start + int(DECODE_SAMPLE_RATE * 0.08)] ** 2))
        for start in expected
    ]

    assert audio.sample_rate == DECODE_SAMPLE_RATE
    assert starts.tolist() == expected.tolist()
    assert np.diff(expected).tolist() == [DECODE_SAMPLE_RATE // 2] * 8
    assert all(energies[index] > energies[index + 1] for index in (0, 4))


def test_click_track_requires_a_positive_duration() -> None:
    with pytest.raises(ValueError, match="seconds must be positive"):
        synthesize_click_track(0)


def test_evaluate_passes_a_perfect_tracker() -> None:
    result = evaluate(_perfect_tracker(), 8)

    assert result == {
        "expected_beats": 15,
        "matched_beats": 15,
        "detected_beats": 15,
        "downbeats": 4,
        "bpm": 120.0,
        "failures": [],
    }


def test_evaluate_flags_swapped_beat_and_downbeat_outputs() -> None:
    expected = _times(0.5, 8, 0.5)
    downbeats = expected[::4]
    tracker = _FakeTracker("fake/swapped", TrackedBeats(downbeats, expected))

    result = evaluate(tracker, 8)

    failures = result["failures"]
    assert "beat_recall" in failures
    assert result["detected_beats"] == len(downbeats)


def test_evaluate_flags_double_tempo() -> None:
    beats = _times(0.25, 8, 0.25)
    downbeats = _times(0.25, 8, 2.0)
    tracker = _FakeTracker("fake/double-tempo", TrackedBeats(beats, downbeats))

    result = evaluate(tracker, 8)

    assert result["bpm"] == 240.0
    assert result["failures"] == ["tempo"]


def test_evaluate_flags_missing_downbeats() -> None:
    expected = _times(0.5, 8, 0.5)
    tracker = _FakeTracker("fake/no-downbeats", TrackedBeats(expected, ()))

    result = evaluate(tracker, 8)

    assert result["failures"] == ["downbeats"]


def test_evaluate_reports_no_beats_as_zero_recall() -> None:
    tracker = _FakeTracker("fake/no-beats", TrackedBeats((), ()))

    result = evaluate(tracker, 8)

    assert result == {
        "expected_beats": 15,
        "matched_beats": 0,
        "detected_beats": 0,
        "downbeats": 0,
        "bpm": None,
        "failures": ["beat_recall"],
    }


def test_run_loads_a_fake_tracker_and_keeps_its_measurements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tracker = _perfect_tracker()
    fake_loader = Mock(return_value=tracker)
    monkeypatch.setattr(tracker_module, "BeatThisTracker", fake_loader)

    result = smoke_module._run("small0", 8)

    fake_loader.assert_called_once_with(
        "small0", checkpoint_dir=smoke_module._CHECKPOINT_DIR, threads=smoke_module._TORCH_THREADS
    )
    assert result["expected_beats"] == 15
    assert result["matched_beats"] == 15
    assert result["failures"] == []
    assert result["checkpoint"] == "small0"
    assert result["seconds"] == 8
    assert result["peak_memory_bytes"] > 0


@pytest.mark.parametrize(
    ("failures", "expected_status"),
    [([], 0), (["tempo"], 1)],
)
def test_main_returns_smoke_status_and_prints_one_json_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failures: list[str],
    expected_status: int,
) -> None:
    measurements: dict[str, object] = {
        "expected_beats": 15,
        "matched_beats": 15,
        "detected_beats": 15,
        "downbeats": 4,
        "bpm": 120.0,
        "failures": failures,
    }
    monkeypatch.setattr(sys, "argv", ["audio-analysis-smoke", "--seconds", "8"])
    monkeypatch.setattr("src.audio_analysis.smoke._run", lambda _checkpoint, _seconds: measurements)

    result = main()
    output = capsys.readouterr().out

    assert result == expected_status
    assert output.count("\n") == 1
    assert json.loads(output) == measurements


def test_main_prints_unexpected_exception_type_and_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["audio-analysis-smoke"])

    def fail(_checkpoint: str, _seconds: int) -> dict[str, object]:
        raise RuntimeError("model load detail")

    monkeypatch.setattr("src.audio_analysis.smoke._run", fail)

    assert main() == 1
    output = capsys.readouterr().out
    assert output.count("\n") == 1
    assert json.loads(output) == {
        "error_type": "RuntimeError",
        "error_message": "model load detail",
    }
