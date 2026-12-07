"""Suno protocol constants shared by the adapter and higher level domains."""

from __future__ import annotations

from typing import Final

__all__ = ["SUNO_MODEL_PATTERN", "SUNO_VARIETY_MAX"]

SUNO_MODEL_PATTERN: Final = r"\A[a-z0-9][a-z0-9.-]{0,31}\Z"
SUNO_VARIETY_MAX: Final = 4
