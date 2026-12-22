"""Decode a stored audio file to the mono PCM the analyzers take (ffmpeg, under a deadline)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import numpy as np

from src.api.services.media_tools import (
    MediaToolError,
    MediaToolNotFoundError,
    MediaToolTimeoutError,
    run_media_command,
)
from src.audio_analysis.types import DECODE_SAMPLE_RATE, DecodedAudio
from src.core.enums import AudioAnalysisErrorCode

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["AudioDecodeError", "decode_audio"]

_BYTES_PER_SAMPLE: Final = 4


class AudioDecodeError(Exception):
    """The file cannot be analyzed; ``code`` is why (``decode_failed``, ``audio_too_long`` or
    ``timeout``)."""

    def __init__(self, code: AudioAnalysisErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


async def decode_audio(path: Path, *, max_seconds: int, timeout_seconds: float) -> DecodedAudio:
    """Decode ``path`` to mono ``float32`` at 22,050 Hz.

    ffmpeg is asked for one second more than ``max_seconds``, so a file far longer than the
    limit never fills memory and is still recognised as too long.

    Raises:
        AudioDecodeError: ``decode_failed`` (ffmpeg refused the file, or gave no samples),
            ``audio_too_long`` (more than ``max_seconds``) or ``timeout``.
        MediaToolNotFoundError: ffmpeg is not installed: the analyzer is misconfigured, which
            is not the file's fault.
    """
    try:
        result = await run_media_command(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(path),
                "-t",
                str(max_seconds + 1),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(DECODE_SAMPLE_RATE),
                "-f",
                "f32le",
                "-",
            ],
            timeout_seconds=timeout_seconds,
        )
    except MediaToolTimeoutError:
        raise AudioDecodeError(AudioAnalysisErrorCode.TIMEOUT) from None
    except MediaToolNotFoundError:
        raise
    except MediaToolError:
        raise AudioDecodeError(AudioAnalysisErrorCode.DECODE_FAILED) from None
    usable = len(result.stdout) - len(result.stdout) % _BYTES_PER_SAMPLE
    if usable == 0:
        raise AudioDecodeError(AudioAnalysisErrorCode.DECODE_FAILED)
    samples = np.frombuffer(result.stdout, dtype="<f4", count=usable // _BYTES_PER_SAMPLE).astype(
        np.float32
    )
    if not bool(np.isfinite(samples).all()):
        raise AudioDecodeError(AudioAnalysisErrorCode.DECODE_FAILED)
    if len(samples) > max_seconds * DECODE_SAMPLE_RATE:
        raise AudioDecodeError(AudioAnalysisErrorCode.AUDIO_TOO_LONG)
    return DecodedAudio(samples=samples, sample_rate=DECODE_SAMPLE_RATE)
