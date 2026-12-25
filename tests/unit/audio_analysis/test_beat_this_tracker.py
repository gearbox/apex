"""The Beat This! adapter's lazy imports, local checkpoint and result contract."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import Mock, call

import numpy as np
import pytest

from src.audio_analysis.beat_this_tracker import BeatThisTracker
from src.audio_analysis.types import DECODE_SAMPLE_RATE, DecodedAudio

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

pytestmark = pytest.mark.unit


def _fake_modules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    beats: Sequence[float | np.floating[Any]] = (0.5, 1.0),
    downbeats: Sequence[float | np.floating[Any]] = (0.5,),
) -> tuple[Mock, Mock]:
    torch = SimpleNamespace(set_num_threads=Mock())
    model = Mock(return_value=(beats, downbeats))
    inference = SimpleNamespace(Audio2Beats=Mock(return_value=model))
    beat_this = ModuleType("beat_this")
    monkeypatch.setitem(sys.modules, "torch", cast("ModuleType", torch))
    monkeypatch.setitem(sys.modules, "beat_this", beat_this)
    monkeypatch.setitem(sys.modules, "beat_this.inference", cast("ModuleType", inference))
    return torch.set_num_threads, inference.Audio2Beats


def test_adapter_sets_threads_once_and_keeps_beats_before_downbeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_threads, build_model = _fake_modules(monkeypatch)
    checkpoint = tmp_path / "final0.ckpt"
    checkpoint.touch()

    tracker = BeatThisTracker("final0", checkpoint_dir=tmp_path, threads=3)
    result = tracker.track(DecodedAudio(np.zeros(100, dtype=np.float32), DECODE_SAMPLE_RATE))

    assert tracker.name == "beat_this/final0"
    assert set_threads.call_args_list == [call(3)]
    assert build_model.call_args.kwargs == {
        "checkpoint_path": str(checkpoint),
        "device": "cpu",
        "float16": False,
        "dbn": False,
    }
    assert result.beats_s == (0.5, 1.0)
    assert result.downbeats_s == (0.5,)
    assert all(type(time_s) is float for time_s in (*result.beats_s, *result.downbeats_s))


def test_missing_checkpoint_fails_before_torch_or_model_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_threads, build_model = _fake_modules(monkeypatch)

    with pytest.raises(FileNotFoundError):
        BeatThisTracker("small0", checkpoint_dir=tmp_path, threads=2)

    set_threads.assert_not_called()
    build_model.assert_not_called()


def test_adapter_rejects_a_different_sample_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_modules(monkeypatch)
    (tmp_path / "final0.ckpt").touch()
    tracker = BeatThisTracker("final0", checkpoint_dir=tmp_path, threads=2)

    with pytest.raises(ValueError, match=f"expected {DECODE_SAMPLE_RATE} Hz audio"):
        tracker.track(DecodedAudio(np.zeros(100, dtype=np.float32), 44_100))


def test_adapter_passes_python_float_times_through_in_the_locked_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_modules(monkeypatch, beats=(np.float32(1.25),), downbeats=(np.float32(1.25),))
    (tmp_path / "small0.ckpt").touch()
    tracker = BeatThisTracker("small0", checkpoint_dir=tmp_path, threads=1)

    result = tracker.track(DecodedAudio(np.zeros(100, dtype=np.float32), DECODE_SAMPLE_RATE))

    assert tracker.name == "beat_this/small0"
    assert result.beats_s == (1.25,)
    assert result.downbeats_s == (1.25,)
    assert type(result.beats_s[0]) is float
    assert type(result.downbeats_s[0]) is float


def test_fake_model_receives_the_decoded_array_and_sample_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_modules(monkeypatch)
    (tmp_path / "final0.ckpt").touch()
    tracker = BeatThisTracker("final0", checkpoint_dir=tmp_path, threads=2)
    samples = np.zeros(100, dtype=np.float32)

    tracker.track(DecodedAudio(samples, DECODE_SAMPLE_RATE))

    model: Any = sys.modules["beat_this.inference"].Audio2Beats.return_value
    model.assert_called_once()
    call_samples, sample_rate = model.call_args.args
    assert call_samples is samples
    assert sample_rate == DECODE_SAMPLE_RATE
