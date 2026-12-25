"""The analyzer smoke's synthetic beat grid does not depend on PyTorch."""

from __future__ import annotations

import numpy as np
import pytest

from src.audio_analysis.smoke import synthesize_click_track
from src.audio_analysis.types import DECODE_SAMPLE_RATE

pytestmark = pytest.mark.unit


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
