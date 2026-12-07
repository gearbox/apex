from __future__ import annotations

import math

import pytest

from src.integrations.suno.download_format import (
    WAV_BYTES_PER_SECOND,
    WAV_HEADROOM,
    download_format_for,
)


def test_wav_rate_uses_the_recorded_measurement_with_headroom() -> None:
    assert WAV_BYTES_PER_SECOND == 192_066
    assert WAV_HEADROOM == 1.10


def test_wav_is_used_under_and_at_the_byte_cap() -> None:
    duration_s = 212.24
    estimate = math.ceil(duration_s * WAV_BYTES_PER_SECOND * WAV_HEADROOM)

    assert download_format_for("wav", duration_s, estimate + 1) == "wav"
    assert download_format_for("wav", duration_s, estimate) == "wav"


def test_wav_falls_back_to_mp3_over_the_byte_cap() -> None:
    duration_s = 212.24
    estimate = math.ceil(duration_s * WAV_BYTES_PER_SECOND * WAV_HEADROOM)

    assert download_format_for("wav", duration_s, estimate - 1) == "mp3"


def test_configured_mp3_stays_mp3_even_when_a_wav_would_fit() -> None:
    assert download_format_for("mp3", 1.0, 1_000_000) == "mp3"


@pytest.mark.parametrize(("duration_s", "max_bytes"), [(0.0, 100), (-1.0, 100), (20.0, 0)])
def test_missing_or_invalid_budget_uses_the_smaller_format(
    duration_s: float, max_bytes: int
) -> None:
    assert download_format_for("wav", duration_s, max_bytes) == "mp3"
