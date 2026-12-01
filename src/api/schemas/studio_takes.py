"""Request / response DTOs for studio shot takes (``docs/contracts/studio-contract.md`` §20).

A take is a video rendered from one shot of a storyboard. Reads never carry the prompt, except
``TakeDetailOut`` (the owner's own text, never logged).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import msgspec
from msgspec import Meta

from src.core.enums import (
    StudioTakeErrorCode,
    StudioTakeMode,
    StudioTakePromptSource,
    StudioTakeStatus,
    VideoResolution,
)
from src.studio.constraints import TAKE_MAX_SHOTS_PER_REQUEST, TAKE_PROMPT_MAX_CHARS

__all__ = [
    "PickOut",
    "PickPut",
    "ShotOut",
    "ShotPickOut",
    "ShotsOut",
    "TakeCreate",
    "TakeDetailOut",
    "TakeOut",
    "TakeOutputOut",
    "TakePatch",
    "TakeQuoteItemOut",
    "TakeQuoteOut",
    "TakesOut",
]

_ShotIds = Annotated[tuple[UUID, ...], Meta(max_length=TAKE_MAX_SHOTS_PER_REQUEST)]
_Prompt = Annotated[str, Meta(min_length=1, max_length=TAKE_PROMPT_MAX_CHARS)]


class TakeCreate(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    """Render takes (``POST /v1/studio/storyboards/{id}/takes``)."""

    scope: Literal["missing", "shots"]
    """``"shots"``: the named shots. ``"missing"``: every shot without a usable take."""
    shot_ids: _ShotIds = ()
    """1-300 shots, required for ``"shots"`` and not allowed for ``"missing"``."""
    resolution: VideoResolution = VideoResolution.RES_720P
    prompts: dict[UUID, _Prompt] | None = None
    """An edited or AI prompt per shot (only with ``"shots"``); others use the template."""
    prompt_sources: dict[UUID, Literal["edited", "ai"]] | None = None
    """Who wrote each entry of ``prompts``; required for every one of them."""
    expected_tokens: Annotated[int, Meta(ge=0)]
    """The quote's ``total_tokens``; a changed price is ``409 quote_changed``."""


class TakePatch(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    """Show a take in the library Gallery, or hide it again."""

    in_library: bool


class PickPut(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    """Pick a take for a shot; ``null`` unpicks."""

    take_id: UUID | None


class TakeQuoteItemOut(msgspec.Struct, kw_only=True):
    shot_id: UUID
    mode: StudioTakeMode
    reference_count: int
    duration_s: int
    tokens: int


class TakeQuoteOut(msgspec.Struct, kw_only=True):
    """What the render would cost: a confirmation, not a reservation (S4b-14)."""

    resolution: VideoResolution
    takes: list[TakeQuoteItemOut]
    total_tokens: int


class TakeOutputOut(msgspec.Struct, kw_only=True):
    """The take's finished video, served by the content proxy (the owner's cookie)."""

    id: UUID
    content_url: str


class TakeOut(msgspec.Struct, kw_only=True):
    """A take as the shots list shows it: its own state plus what the job says (never copied)."""

    id: UUID
    shot_id: UUID
    status: StudioTakeStatus
    """``queued`` (not sent), ``submitted`` (a job exists: see ``job_status``) or ``failed``."""
    job_status: str | None
    """The job's own status; ``null`` before the take is sent or after its job was deleted."""
    usable: bool
    """Fits this storyboard's shot: same fingerprint, completed, not expired, long enough."""
    stale: bool
    """Rendered from what the shot said before it was edited (its fingerprint differs)."""
    expired: bool
    mode: StudioTakeMode
    duration_s: int
    resolution: str
    prompt_source: StudioTakePromptSource
    in_library: bool
    output: TakeOutputOut | None
    error_code: StudioTakeErrorCode | None
    created_at: datetime


class TakeDetailOut(msgspec.Struct, kw_only=True):
    """One take with its prompt (the owner's own text)."""

    id: UUID
    audio_version_id: UUID
    shot_id: UUID
    storyboard_id: UUID | None
    fingerprint: str
    status: StudioTakeStatus
    job_status: str | None
    expired: bool
    mode: StudioTakeMode
    duration_s: int
    resolution: str
    aspect_ratio: str
    prompt: str
    prompt_source: StudioTakePromptSource
    reference_count: int
    quoted_tokens: int
    in_library: bool
    output: TakeOutputOut | None
    error_code: StudioTakeErrorCode | None
    created_at: datetime


class TakesOut(msgspec.Struct, kw_only=True):
    """The takes a render request queued (or replayed)."""

    takes: list[TakeDetailOut]


class ShotPickOut(msgspec.Struct, kw_only=True):
    take_id: UUID
    usable: bool


class ShotOut(msgspec.Struct, kw_only=True):
    shot_id: UUID
    fingerprint: str
    duration_ms: int
    takes: list[TakeOut]
    """Every take of this shot id, newest first - those of an edited shot too, marked ``stale``."""
    pick: ShotPickOut | None


class ShotsOut(msgspec.Struct, kw_only=True):
    storyboard_id: UUID
    shots: list[ShotOut]
    """In document order."""


class PickOut(msgspec.Struct, kw_only=True):
    audio_version_id: UUID
    shot_id: UUID
    take_id: UUID | None


"""The pick after the change: ``take_id`` is ``null`` when the shot has none."""
