"""Request / response DTOs for studio final cuts (``docs/contracts/studio-contract.md``).

A final cut is the picked takes and the song assembled into one music video.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

import msgspec
from msgspec import Meta

from src.core.enums import (
    StudioFinalCutErrorCode,
    StudioFinalCutProblemCode,
    StudioFinalCutShotReason,
    StudioFinalCutStatus,
    VideoResolution,
)

__all__ = [
    "FinalCutCreate",
    "FinalCutOut",
    "FinalCutProblemOut",
    "FinalCutQuoteOut",
    "FinalCutShotProblemOut",
    "FinalCutVideoOut",
    "FinalCutsOut",
]


class FinalCutCreate(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    """Cut a storyboard (``POST /v1/studio/storyboards/{id}/final-cuts``)."""

    resolution: VideoResolution | None = None
    """``null``: the lowest resolution among the picked takes."""
    expected_tokens: Annotated[int, Meta(ge=0)]
    """The quote's ``price_tokens``; a changed price is ``409 quote_changed``."""


class FinalCutShotProblemOut(msgspec.Struct, kw_only=True):
    shot_id: UUID
    reason: StudioFinalCutShotReason


class FinalCutProblemOut(msgspec.Struct, kw_only=True):
    """One thing that stands between the storyboard and a cut."""

    code: StudioFinalCutProblemCode
    shots: list[FinalCutShotProblemOut] | None = None
    """Set for ``shots_not_ready``, in document order."""


class FinalCutQuoteOut(msgspec.Struct, kw_only=True):
    """Whether the cut can be made, and what it would cost: a confirmation, not a reservation."""

    ready: bool
    problems: list[FinalCutProblemOut]
    price_tokens: int
    """``0`` when ``existing_cut_id`` is set: the same cut is returned, nothing is charged."""
    default_resolution: VideoResolution | None
    """The lowest among the picked takes; ``null`` while no shot has a pick."""
    resolution: VideoResolution | None
    """The one asked for, else the default."""
    width: int | None
    height: int | None
    duration_ms: int
    estimated_max_bytes: int | None
    existing_cut_id: UUID | None
    """A cut of exactly this plan that is queued, running, or finished with its video."""


class FinalCutVideoOut(msgspec.Struct, kw_only=True):
    """The finished video: a library upload, served by the content proxy (the owner's cookie)."""

    id: UUID
    content_url: str


class FinalCutOut(msgspec.Struct, kw_only=True):
    id: UUID
    audio_version_id: UUID
    storyboard_id: UUID | None
    """The storyboard version it was cut from; ``null`` once that version is deleted."""
    status: StudioFinalCutStatus
    error_code: StudioFinalCutErrorCode | None
    """Set exactly when ``failed``; the price has then been refunded."""
    resolution: VideoResolution
    width: int
    height: int
    duration_ms: int
    shot_count: int
    price_tokens: int
    video: FinalCutVideoOut | None
    """Set exactly when ``completed``."""
    created_at: datetime
    completed_at: datetime | None


class FinalCutsOut(msgspec.Struct, kw_only=True):
    final_cuts: list[FinalCutOut]
    """Newest first."""
