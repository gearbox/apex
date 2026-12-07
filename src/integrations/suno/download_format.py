"""Choose a Suno download format before its request can spend a download credit."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from src.integrations.suno.port import DownloadFormat

__all__ = ["WAV_BYTES_PER_SECOND", "WAV_HEADROOM", "download_format_for"]

# Measured 2026-12-06 with ffprobe on ``agent_prompts/Tell me.wav``: 48 kHz, 16-bit,
# stereo PCM; 212.24 seconds and 40,763,930 bytes. The measured rate is 192,065.256 bytes/s;
# rounding up to the next byte per second keeps the estimate conservative.
WAV_BYTES_PER_SECOND: Final = 192_066
WAV_HEADROOM: Final = 1.10


def download_format_for(
    configured: DownloadFormat, duration_s: float, max_bytes: int
) -> DownloadFormat:
    """Use MP3 when a WAV estimate plus headroom would exceed the upload cap."""
    if configured == "mp3":
        return "mp3"
    if not math.isfinite(duration_s) or duration_s <= 0 or max_bytes <= 0:
        return "mp3"

    estimated_wav_bytes = math.ceil(duration_s * WAV_BYTES_PER_SECOND * WAV_HEADROOM)
    return "mp3" if estimated_wav_bytes > max_bytes else "wav"
