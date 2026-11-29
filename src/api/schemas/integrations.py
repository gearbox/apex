"""Request and response schemas of the Suno link: ``/v1/integrations/suno`` and the studio's
Suno imports (see studio-contract §17)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

import msgspec

from src.api.schemas.studio import SunoImportOut, TimelineSummaryOut, TrackAudioOut
from src.core.enums import ExternalLinkStatus

__all__ = [
    "SunoAuthorizeOut",
    "SunoAuthorizeRequest",
    "SunoConnectionOut",
    "SunoDocumentsMode",
    "SunoSongImportOut",
    "SunoSongImportRequest",
    "SunoSongOut",
    "SunoSongPageOut",
    "SunoTimelineImportOut",
    "SunoTimelineImportRequest",
    "SunoTimingCounts",
    "SunoTimingStatus",
]

# ``\A`` and ``\Z``: msgspec searches, and ``$`` would admit a trailing newline.
SunoSongId = Annotated[str, msgspec.Meta(min_length=1, max_length=64, pattern=r"\A[A-Za-z0-9-]+\Z")]
SunoDocumentsMode = Literal["import", "current", "none"]
SunoTimingStatus = Literal[
    "complete", "processing", "unavailable", "skipped", "failed", "unmatched"
]


class SunoAuthorizeRequest(msgspec.Struct, kw_only=True, forbid_unknown_fields=True):
    """Start connecting a Suno account."""

    return_to: Annotated[str, msgspec.Meta(max_length=512)] | None = None
    """A same-origin path of the app to come back to; ``/studio/integrations`` when omitted."""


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


class SunoTimelineImportRequest(msgspec.Struct, forbid_unknown_fields=True):
    """No fields: the audio version names the song."""


class SunoTimelineImportOut(msgspec.Struct, kw_only=True):
    timeline: TimelineSummaryOut
    timing_counts: SunoTimingCounts
