"""The port the application talks to Suno through, and the values it returns.

The values are ours, not Suno's: the REST adapter converts the wire Structs (``wire.py``) into
them, so no caller depends on Suno's response layout. Text a user wrote or Suno generated from it
(titles, lyrics, style, sung words) and the download URL are kept out of every ``repr``.

Generation arrives with S2b and analysis with S4; neither has a method yet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    "AlignmentStatus",
    "DownloadFormat",
    "DownloadStatus",
    "SongPage",
    "SunoAlignment",
    "SunoClientPort",
    "SunoDownload",
    "SunoDownloadFetcherPort",
    "SunoSong",
    "SunoWord",
]

type AlignmentStatus = Literal["complete", "processing", "unavailable"]
type DownloadStatus = Literal["ok", "processing", "requires_credit"]
type DownloadFormat = Literal["mp3", "wav"]


@dataclass(frozen=True, slots=True)
class SunoSong:
    """One clip of the user's own library (``GET /library`` items and ``GET /audio/{id}``)."""

    id: str
    title: str = field(repr=False)
    status: str
    """Suno's own state; only ``complete`` clips can be imported."""
    duration_s: float | None
    """Seconds. Always set on a ``complete`` song; an unfinished one may not have it yet."""
    created_at: datetime
    image_url: str | None = field(repr=False)
    lyrics: str | None = field(repr=False)
    style: str | None = field(repr=False)
    negative_style: str | None = field(repr=False)
    """The styles Suno was told to avoid; absent from clips that have none."""


@dataclass(frozen=True, slots=True)
class SongPage:
    items: tuple[SunoSong, ...]
    next_cursor: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class SunoWord:
    """One **tokenizer piece** of Suno's lyric alignment (not necessarily a whole word)."""

    text: str = field(repr=False)
    start_s: float
    end_s: float
    success: bool
    """``False``: Suno could not place the piece and inferred its span."""
    p_align: float | None


@dataclass(frozen=True, slots=True)
class SunoAlignment:
    status: AlignmentStatus
    words: tuple[SunoWord, ...]
    """Empty unless ``complete`` (and legitimately empty for an instrumental)."""


@dataclass(frozen=True, slots=True)
class SunoDownload:
    status: DownloadStatus
    url: str | None = field(repr=False)
    """Set when ``status`` is ``ok``. It expires: fetch it at once, never store or log it."""
    expires_at: datetime | None
    format: str | None


class SunoClientPort(Protocol):
    """Suno's REST API as the application uses it. Every call carries one user's access token.

    Raises:
        SunoError: Any failure; ``SunoUnauthorized`` when the token is refused.
    """

    async def list_songs(self, token: str, *, cursor: str | None, limit: int) -> SongPage: ...

    async def get_song(self, token: str, song_id: str) -> SunoSong: ...

    async def get_lyrics_alignment(self, token: str, song_id: str) -> SunoAlignment: ...

    async def request_download(
        self, token: str, song_id: str, *, fmt: DownloadFormat, confirm: bool
    ) -> SunoDownload:
        """Ask for a download URL. ``confirm`` approves spending a download credit."""
        ...


class SunoDownloadFetcherPort(Protocol):
    """Fetches the file behind a download URL, with no credentials."""

    async def fetch(self, url: str, *, max_bytes: int) -> bytes:
        """The file's bytes.

        Raises:
            SunoUnavailable: The URL or a redirect is not allowed, the body is larger than
                ``max_bytes``, or the transfer failed.
        """
        ...
