"""Request and response schemas of the Suno link: ``/v1/integrations/suno`` and the studio's
Suno imports (see studio-contract §17)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

import msgspec

from src.api.schemas.studio import SunoImportOut, TimelineSummaryOut, TrackAudioOut
from src.core.enums import ExternalLinkStatus

__all__ = [
    "SunoAccountCapabilitiesOut",
    "SunoAccountOut",
    "SunoAuthorizeOut",
    "SunoAuthorizeRequest",
    "SunoConnectionOut",
    "SunoCoverImportRequest",
    "SunoDocumentsMode",
    "SunoSongDetailOut",
    "SunoSongImportOut",
    "SunoSongImportRequest",
    "SunoSongOptionsOut",
    "SunoSongOut",
    "SunoSongPageOut",
    "SunoTimelineImportOut",
    "SunoTimelineImportRequest",
    "SunoTimingCounts",
    "SunoTimingStatus",
    "SunoVoiceCollection",
    "SunoVoiceOut",
    "SunoVoicePageOut",
]

# ``\A`` and ``\Z``: msgspec searches, and ``$`` would admit a trailing newline.
SunoSongId = Annotated[str, msgspec.Meta(min_length=1, max_length=64, pattern=r"\A[A-Za-z0-9-]+\Z")]
SunoDocumentsMode = Literal["import", "current", "none"]
SunoVoiceCollection = Literal["own", "loved"]
SunoTimingStatus = Literal[
    "complete", "processing", "unavailable", "skipped", "failed", "unmatched"
]


class SunoAuthorizeRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Start connecting a Suno account."""

    return_to: Annotated[str, msgspec.Meta(max_length=512)] | None = None
    """A same-origin path of the app to come back to; ``/app/studio/integrations`` when omitted."""
    generate: bool = False
    """Also ask for permission to spend Suno credits (``credits:spend``), so songs can be
    generated. ``404`` while generation is off."""


class SunoAuthorizeOut(msgspec.Struct, kw_only=True):
    authorization_url: str
    """Navigate the browser here (top-level). Single use, and short-lived."""


class SunoConnectionOut(msgspec.Struct, kw_only=True):
    """The caller's Suno connection. Never a token, and never the Suno account's name or handle."""

    connected: bool
    """Whether a link exists. With ``status = "reauth_required"`` it exists but no longer works:
    the user connects again."""
    status: ExternalLinkStatus | None
    scopes: str | None
    """The granted scopes, as Suno returned them."""
    connected_at: datetime | None
    can_generate: bool
    """Whether the grant includes ``credits:spend``. Without it, connect again with
    ``generate: true`` to allow generating."""


class SunoSongOut(msgspec.Struct, kw_only=True):
    """A song of the user's Suno library. Passed through, never stored; no lyrics text."""

    id: str
    title: str
    duration_ms: int | None
    """``null`` only for a clip Suno has not finished."""
    created_at: datetime
    has_lyrics: bool
    """Without lyrics, import with ``documents: "none"`` (or ``"current"``)."""
    image_url: str | None


class SunoSongPageOut(msgspec.Struct, kw_only=True):
    items: list[SunoSongOut]
    next_cursor: str | None


class SunoSongOptionsOut(msgspec.Struct, kw_only=True):
    model: str | None
    weirdness: float | None
    style_influence: float | None
    variety: int | None


class SunoSongDetailOut(msgspec.Struct, kw_only=True):
    """One song from the caller's Suno library, with text passed through and never stored."""

    id: str
    title: str
    duration_ms: int
    created_at: datetime
    image_url: str | None
    has_lyrics: bool
    style: str
    exclude: str
    lyrics: str
    options: SunoSongOptionsOut | None
    max_mode: bool


class SunoAccountCapabilitiesOut(msgspec.Struct, kw_only=True):
    """What the account can do, from its plan's features."""

    generate_custom: bool
    """Generate songs here: the plan allows custom generation **and** the connection includes
    ``credits:spend``."""
    advanced_controls: bool
    """Styles to avoid and a vocal gender."""
    voices: bool
    download: bool


class SunoAccountOut(msgspec.Struct, kw_only=True):
    """The user's Suno plan and credits. Passed through, never stored."""

    plan_name: str
    credits_remaining: int
    """Song-generation credits."""
    download_credits_remaining: int
    """Keeping a song may spend one (asked first)."""
    monthly_limit: int
    allowed_models: list[str]
    """The ``model`` values a generation may send."""
    can: SunoAccountCapabilitiesOut


class SunoVoiceOut(msgspec.Struct, kw_only=True):
    """A voice of the user's Suno account. Passed through, never stored."""

    id: str
    """What ``voice_id`` and an artist's ``suno_voice_id`` take."""
    name: str
    image_url: str | None
    is_owned: bool


class SunoVoicePageOut(msgspec.Struct, kw_only=True):
    items: list[SunoVoiceOut]
    next_cursor: str | None


class SunoSongImportRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Import one Suno song into a track. Re-callable: after a typed ``409``, send it again."""

    song_id: SunoSongId
    documents: SunoDocumentsMode = "import"
    """``import``: the song's title, style and lyrics become the track's current plan and lyrics.
    ``current``: the audio links the track's current plan and lyrics. ``none``: no links."""
    timing: bool = True
    """Fetch Suno's word timing and save it as a timeline (never made current)."""
    confirm_download_credit: bool = False
    """Approve spending one Suno download credit, after ``suno_download_requires_credit``."""


class SunoTimingCounts(msgspec.Struct, kw_only=True):
    lines_timed: int
    lines_untimed: int
    words_dropped: int
    """Matched words whose time could not be kept (they would overlap, or run past the audio)."""


class SunoSongImportOut(msgspec.Struct, kw_only=True):
    audio: TrackAudioOut
    documents: SunoImportOut | None
    """The importer's report; ``null`` unless ``documents`` was ``"import"``."""
    timing_status: SunoTimingStatus
    """``complete``: a timeline was saved. ``processing``: ask later. ``unavailable``: Suno has no
    timing. ``skipped``: not asked, or the audio links no lyrics. ``failed``: the timing could not
    be mapped (the import is kept). ``unmatched``: it timed none of the linked lyric lines, so no
    timeline was saved (the import is kept)."""
    timeline: TimelineSummaryOut | None
    """The saved ``aligner`` timeline, never current: the user reviews it and sets it current."""
    timing_counts: SunoTimingCounts | None
    """What the mapping did, for ``complete`` and ``unmatched``; else ``null``."""
    reused_asset: bool
    """The song's file was already in the library, so nothing was downloaded."""
    documents_missing: bool
    """Keeping a generated song only: the plan or lyrics it was made from were deleted since, so
    the audio version links less than that (the UI should say so). ``false`` otherwise."""


class SunoTimelineImportRequest(msgspec.Struct, forbid_unknown_fields=True):
    """No fields: the audio version names the song."""


class SunoCoverImportRequest(msgspec.Struct, forbid_unknown_fields=True):
    """No fields: the audio version names the song and the track."""


class SunoTimelineImportOut(msgspec.Struct, kw_only=True):
    timeline: TimelineSummaryOut
    timing_counts: SunoTimingCounts
