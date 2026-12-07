"""Request and response schemas of Suno generation (S2b; see studio-contract §18).

A generation's frozen request body is never returned: only its ``model``, ``vocal_gender`` and
``voice_id`` are read back from it. The song versions are named ``SunoSongVersionOut`` so that
they never collide with the Suno **library** item ``SunoSongOut`` (§17).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

import msgspec
from msgspec import Meta

from src.api.schemas.studio import SunoControlsIn, SunoControlsOut, SunoVoiceId
from src.core.enums import (
    SunoGenerationErrorCode,
    SunoGenerationStatus,
    SunoSongStatus,
    SunoVoiceSource,
)
from src.studio.constraints import SUNO_MODEL_PATTERN

__all__ = [
    "SunoControlsIn",
    "SunoControlsOut",
    "SunoGenerationCreate",
    "SunoGenerationDetailOut",
    "SunoGenerationOut",
    "SunoModelName",
    "SunoSongKeepRequest",
    "SunoSongVersionOut",
    "SunoVocalGender",
]

# ``\A`` and ``\Z``: msgspec searches, and ``$`` would admit a trailing newline.
SunoModelName = Annotated[str, Meta(pattern=SUNO_MODEL_PATTERN)]
SunoVocalGender = Literal["male", "female"]


class SunoGenerationCreate(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Generate two songs of a track on the user's Suno account."""

    plan_version_id: UUID | None = None
    lyrics_version_id: UUID | None = None
    """The pair to sing, exactly as the Suno export takes it: both omitted is the current pair, a
    plan alone that plan without lyrics, lyrics alone the current plan with those lyrics."""
    model: SunoModelName | None = None
    """One of the account's ``allowed_models``; the plan's default when omitted."""
    vocal_gender: SunoVocalGender | None = None
    """Not with a voice: send ``voice_id: null`` to use it with an artist that has one. Neither it
    nor a voice for an instrumental plan."""
    controls: SunoControlsIn | msgspec.UnsetType = msgspec.UNSET
    """Explicit controls for this generation. The server never fills these from the plan."""
    voice_id: SunoVoiceId | msgspec.UnsetType | None = msgspec.UNSET
    """Omitted: the project artist's default voice, if any (never for an instrumental plan).
    ``null``: no voice."""


class SunoSongKeepRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Keep a song: download it into the track as an audio version. Re-callable like the Suno
    import: after a typed ``409``, send it again."""

    timing: bool = True
    """Fetch Suno's word timing and save it as a timeline (never made current)."""
    confirm_download_credit: bool = False
    """Approve spending one Suno download credit, after ``suno_download_requires_credit``."""


class SunoSongVersionOut(msgspec.Struct, kw_only=True):
    """One song a generation made: a candidate until it is kept."""

    id: UUID
    generation_id: UUID
    position: int
    status: SunoSongStatus
    title: str | None
    duration_ms: int | None
    """Set once the song is ``complete``."""
    image_url: str | None
    song_url: str | None
    """The song's page on suno.com ("Open in Suno")."""
    stream_url: str | None
    """Listen through Apex (a same-origin path; the content cookie authenticates ``<audio>``),
    set while the song is ``streaming`` or ``complete``."""
    kept_audio_id: UUID | None
    """The track's audio version kept from this song, if there is one."""


class SunoGenerationDetailOut(msgspec.Struct, kw_only=True):
    suno_code: str
    """Suno's own machine code behind a ``suno_request_refused``."""


class SunoGenerationOut(msgspec.Struct, kw_only=True):
    id: UUID
    track_id: UUID
    status: SunoGenerationStatus
    error_code: SunoGenerationErrorCode | None
    detail: SunoGenerationDetailOut | None
    plan_version_id: UUID | None
    """The plan version it was made from; ``null`` once that version is deleted."""
    lyrics_version_id: UUID | None
    """The lyrics version it sang; ``null`` for none, or once that version is deleted."""
    model: str | None
    vocal_gender: SunoVocalGender | None
    voice_id: str | None
    voice_source: SunoVoiceSource
    controls: SunoControlsOut | None
    created_at: datetime
    submitted_at: datetime | None
    finished_at: datetime | None
    songs: list[SunoSongVersionOut]
    """In Suno's order; empty until Suno accepts the generation. Dismissed songs are gone."""
