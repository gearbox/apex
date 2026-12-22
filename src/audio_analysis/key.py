"""Key estimation from a pitch-class profile (pure numpy).

A Hann STFT is folded into 12 pitch classes and correlated with the 24 rotations of the
Krumhansl-Kessler major and minor profiles. The best match names the key when it correlates well
enough; otherwise there is no clear key, and the answer is ``None`` rather than a guess.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Final

import numpy as np

from src.audio_analysis.types import DECODE_SAMPLE_RATE

if TYPE_CHECKING:
    import numpy.typing as npt

    from src.audio_analysis.types import DecodedAudio

__all__ = ["KrumhanslKeyEstimator"]

_N_FFT: Final = 8192
_HOP: Final = 4096
_LOW_HZ: Final = 55.0
_HIGH_HZ: Final = 1760.0
_MIN_CORRELATION: Final = 0.6
_CHUNK_FRAMES: Final = 128
"""Frames transformed at once, which bounds the working memory of a long track."""
_TONICS: Final = ("C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B")
_MAJOR: Final = (6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88)
_MINOR: Final = (6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17)


def _centered(profile: tuple[float, ...]) -> npt.NDArray[np.float64]:
    values = np.asarray(profile, dtype=np.float64)
    return values - values.mean()


def _profiles() -> list[tuple[str, npt.NDArray[np.float64]]]:
    """Every key's profile: the tonic's pitch class carries the profile's first weight."""
    keys: list[tuple[str, npt.NDArray[np.float64]]] = []
    for mode, profile in (("major", _centered(_MAJOR)), ("minor", _centered(_MINOR))):
        for tonic, name in enumerate(_TONICS):
            keys.append((f"{name} {mode}", np.roll(profile, tonic)))
    return keys


_KEYS: Final = _profiles()


def _pitch_class_of_bins() -> tuple[int, npt.NDArray[np.intp]]:
    """The first FFT bin in range, and the pitch class of each bin from there to the last."""
    frequencies = np.arange(_N_FFT // 2 + 1) * (DECODE_SAMPLE_RATE / _N_FFT)
    in_range = np.flatnonzero((frequencies >= _LOW_HZ) & (frequencies <= _HIGH_HZ))
    semitones = np.round(12 * np.log2(frequencies[in_range] / 440.0)).astype(np.intp)
    return int(in_range[0]), (semitones + 9) % 12


_FIRST_BIN, _PITCH_CLASS = _pitch_class_of_bins()


class KrumhanslKeyEstimator:
    """``name`` is ``key/kk-v1``: a change to the method needs a new name."""

    name = "key/kk-v1"

    def estimate(self, audio: DecodedAudio) -> str | None:
        """The key as ``"<tonic> major|minor"`` (flats, as Suno writes them), or ``None``.

        ``None`` for silence, audio shorter than one window, a flat profile or a best
        correlation below 0.6.

        Raises:
            ValueError: The audio is not at the decode rate.
        """
        if audio.sample_rate != DECODE_SAMPLE_RATE:
            raise ValueError(f"key estimation needs {DECODE_SAMPLE_RATE} Hz audio")
        chroma = self._chroma(audio.samples)
        if chroma is None:
            return None
        chroma = chroma - chroma.mean()
        norm = float(np.linalg.norm(chroma))
        if not math.isfinite(norm) or norm <= 1e-9 * max(1.0, float(np.abs(chroma).max())):
            return None
        best_name: str | None = None
        best = -2.0
        for name, profile in _KEYS:
            correlation = float(chroma @ profile) / (norm * float(np.linalg.norm(profile)))
            if correlation > best:
                best, best_name = correlation, name
        return best_name if best >= _MIN_CORRELATION else None

    @staticmethod
    def _chroma(samples: npt.NDArray[np.float32]) -> npt.NDArray[np.float64] | None:
        """Summed magnitude per pitch class over every frame, or ``None`` for silence."""
        if len(samples) < _N_FFT:
            return None
        frames = np.lib.stride_tricks.sliding_window_view(samples, _N_FFT)[::_HOP]
        window = np.hanning(_N_FFT)
        last_bin = _FIRST_BIN + len(_PITCH_CLASS)
        spectrum = np.zeros(len(_PITCH_CLASS), dtype=np.float64)
        for start in range(0, len(frames), _CHUNK_FRAMES):
            block = np.abs(np.fft.rfft(frames[start : start + _CHUNK_FRAMES] * window, axis=1))
            spectrum += block[:, _FIRST_BIN:last_bin].sum(axis=0)
        chroma = np.bincount(_PITCH_CLASS, weights=spectrum, minlength=12).astype(np.float64)
        return chroma if float(chroma.sum()) > 0.0 else None
