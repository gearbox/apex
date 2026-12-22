"""C2: the numpy key estimator (``src/audio_analysis/key.py``)."""

from __future__ import annotations

import numpy as np
import pytest

from src.audio_analysis.key import KrumhanslKeyEstimator
from src.audio_analysis.types import DECODE_SAMPLE_RATE, DecodedAudio

_NOTES = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")


def _frequency(semitones_above_c4: int) -> float:
    return 261.6256 * 2 ** (semitones_above_c4 / 12)


def _chord(root: int, intervals: tuple[int, ...], seconds: float) -> np.ndarray:
    """A triad of notes with four decaying harmonics each."""
    time = np.arange(int(seconds * DECODE_SAMPLE_RATE)) / DECODE_SAMPLE_RATE
    out = np.zeros_like(time)
    for interval in intervals:
        base = _frequency(root + interval)
        for harmonic in range(1, 5):
            out += np.sin(2 * np.pi * base * harmonic * time) / harmonic
    return out


def _progression(tonic: int, minor: bool) -> DecodedAudio:
    """I-IV-V-I (or i-iv-V-i), the dominant major in both."""
    third = 3 if minor else 4
    chords = [
        (tonic, (0, third, 7)),
        (tonic + 5, (0, third, 7)),
        (tonic + 7, (0, 4, 7)),
        (tonic, (0, third, 7)),
    ]
    samples = np.concatenate([_chord(root, intervals, 2.0) for root, intervals in chords])
    peak = float(np.abs(samples).max())
    return DecodedAudio(samples=(samples / peak * 0.8).astype(np.float32), sample_rate=22_050)


@pytest.mark.parametrize(
    ("tonic", "minor", "expected"),
    [
        (0, False, "C major"),
        (9, True, "A minor"),
        (10, False, "Bb major"),
        (6, False, "F# major"),
        (3, True, "Eb minor"),
    ],
)
def test_a_chord_progression_is_recognised(tonic: int, minor: bool, expected: str) -> None:
    # Pitch classes below C4 keep the tonic in the analysed band whatever it is.
    shift = tonic - 12 if tonic > 6 else tonic
    estimator = KrumhanslKeyEstimator()

    assert estimator.estimate(_progression(shift, minor)) == expected


def test_the_name_is_stable() -> None:
    assert KrumhanslKeyEstimator().name == "key/kk-v1"


def test_white_noise_has_no_key() -> None:
    noise = np.random.default_rng(7).standard_normal(22_050 * 10).astype(np.float32) * 0.3

    assert KrumhanslKeyEstimator().estimate(DecodedAudio(noise, 22_050)) is None


def test_silence_has_no_key() -> None:
    audio = DecodedAudio(np.zeros(22_050 * 5, dtype=np.float32), 22_050)

    assert KrumhanslKeyEstimator().estimate(audio) is None


def test_audio_shorter_than_one_window_has_no_key() -> None:
    tone = _chord(0, (0, 4, 7), 0.3)[:8191].astype(np.float32)

    assert KrumhanslKeyEstimator().estimate(DecodedAudio(tone, 22_050)) is None


def test_a_single_window_is_enough() -> None:
    chord = _chord(0, (0, 4, 7), 0.5)[:8192].astype(np.float32)

    assert KrumhanslKeyEstimator().estimate(DecodedAudio(chord, 22_050)) is not None


def test_a_flat_profile_has_no_key() -> None:
    # One tone per pitch class, equally loud: the pitch-class profile is flat.
    time = np.arange(22_050 * 4) / 22_050
    samples = sum(np.sin(2 * np.pi * _frequency(step) * time) for step in range(12))
    audio = DecodedAudio((np.asarray(samples) / 12).astype(np.float32), 22_050)

    assert KrumhanslKeyEstimator().estimate(audio) is None


def test_another_sample_rate_is_refused() -> None:
    with pytest.raises(ValueError, match="22050"):
        KrumhanslKeyEstimator().estimate(DecodedAudio(np.zeros(10, dtype=np.float32), 44_100))
