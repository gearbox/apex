"""The port the application talks to Suno through, and the values it returns.

The values are ours, not Suno's: the REST adapter converts the wire Structs (``wire.py``) into
them, so no caller depends on Suno's response layout. Text a user wrote or Suno generated from it
(titles, lyrics, style, sung words, voice names) and every URL are kept out of every ``repr``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from contextlib import AbstractAsyncContextManager
    from datetime import datetime

__all__ = [
    "AlignmentStatus",
    "DownloadFormat",
    "DownloadStatus",
    "SongPage",
    "SunoAccount",
    "SunoAlignment",
    "SunoAnalysis",
    "SunoBeat",
    "SunoClientPort",
    "SunoCreateBody",
    "SunoCreateControls",
    "SunoCreation",
    "SunoDownload",
    "SunoDownloadFetcherPort",
    "SunoSection",
    "SunoSong",
    "SunoSongOptions",
    "SunoStream",
    "SunoVoice",
    "SunoWord",
    "VocalGender",
    "VoiceCollection",
    "VoicePage",
]

type AlignmentStatus = Literal["complete", "processing", "unavailable"]
type DownloadStatus = Literal["ok", "processing", "requires_credit"]
type DownloadFormat = Literal["mp3", "wav"]
type VocalGender = Literal["male", "female"]
type VoiceCollection = Literal["own", "loved"]


@dataclass(frozen=True, slots=True)
class SunoSongOptions:
    """Validated options Suno returned for one song; Max Mode is display-only."""

    model: str | None
    weirdness: float | None
    style_influence: float | None
    variety: int | None
    max_mode: bool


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
    options: SunoSongOptions
    """Validated song options; Max Mode is shown but never imported into a plan."""
    song_url: str | None = field(default=None, repr=False)
    """The song's page on suno.com (``https`` only); absent from some clips."""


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
class SunoBeat:
    time_s: float
    bar_position: int


@dataclass(frozen=True, slots=True)
class SunoSection:
    start_s: float
    end_s: float
    label: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class SunoAnalysis:
    status: AlignmentStatus
    bpm: float | None = None
    time_signature: int | None = None
    key: str | None = field(default=None, repr=False)
    duration_s: float | None = None
    beats: tuple[SunoBeat, ...] = ()
    sections: tuple[SunoSection, ...] = ()


@dataclass(frozen=True, slots=True)
class SunoDownload:
    status: DownloadStatus
    url: str | None = field(repr=False)
    """Set when ``status`` is ``ok``. It expires: fetch it at once, never store or log it."""
    expires_at: datetime | None
    format: str | None
    credits_remaining: int | None = None
    """The account's remaining **download** credits, sent with ``requires_credit``."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SunoCreateControls:
    """Explicit advanced controls for one custom-mode generation."""

    style_influence: float | None = None
    weirdness: float | None = None
    variety: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class SunoCreateBody:
    """A custom-mode generation request. A ``None`` field is **not sent**: Suno treats a present
    field as set."""

    instrumental: bool
    title: str | None = field(default=None, repr=False)
    style: str | None = field(default=None, repr=False)
    negative_style: str | None = field(default=None, repr=False)
    """Valid only with ``style``."""
    lyrics: str | None = field(default=None, repr=False)
    model: str | None = None
    vocal_gender: VocalGender | None = None
    voice_id: str | None = None
    """Not with ``vocal_gender``. A voice always sings, so it overrides ``instrumental``."""
    controls: SunoCreateControls | None = None


@dataclass(frozen=True, slots=True)
class SunoCreation:
    """What Suno answered to a creation."""

    id: str
    clip_ids: tuple[str, ...]
    """The songs the request made, in Suno's order; never empty, no duplicates."""
    status: str
    """Suno's state at the answer; a replay reads it live."""
    replayed: bool
    """Suno recognised the idempotency key: nothing new was made (or charged)."""


@dataclass(frozen=True, slots=True)
class SunoAccount:
    """The parts of the account's usage Apex shows."""

    plan_name: str
    credits_remaining: int
    download_credits_remaining: int
    monthly_limit: int
    allowed_models: tuple[str, ...]
    features: frozenset[str]


@dataclass(frozen=True, slots=True)
class SunoVoice:
    id: str
    name: str = field(repr=False)
    image_url: str | None = field(repr=False)
    is_owned: bool


@dataclass(frozen=True, slots=True)
class VoicePage:
    items: tuple[SunoVoice, ...]
    next_cursor: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class SunoStream:
    """An open audio stream of one song: its answer's headers and its bytes."""

    status_code: int
    """``200``, or ``206`` for a byte range."""
    content_type: str
    """An ``audio/*`` media type."""
    content_length: int | None
    content_range: str | None
    accept_ranges: str | None
    body: AsyncIterator[bytes] = field(repr=False)
    """Read at most once, while the stream is open.

    Raises (while iterating):
        SunoUnavailable: The transfer broke off.
    """


class SunoClientPort(Protocol):
    """Suno's REST API as the application uses it. Every call carries one user's access token.

    Raises:
        SunoError: Any failure; ``SunoUnauthorized`` when the token is refused.
    """

    async def list_songs(self, token: str, *, cursor: str | None, limit: int) -> SongPage: ...

    async def get_song(self, token: str, song_id: str) -> SunoSong: ...

    async def get_lyrics_alignment(self, token: str, song_id: str) -> SunoAlignment: ...

    async def get_analysis(self, token: str, song_id: str) -> SunoAnalysis: ...

    async def request_download(
        self, token: str, song_id: str, *, fmt: DownloadFormat, confirm: bool
    ) -> SunoDownload:
        """Ask for a download URL. ``confirm`` approves spending a download credit."""
        ...

    async def create_song(
        self, token: str, body: SunoCreateBody, *, idempotency_key: str
    ) -> SunoCreation:
        """Generate songs on the user's credits (needs ``credits:spend``).

        The same key with the same body returns the original songs (Suno keeps a key at least
        24 hours); the same key with another body is refused (:class:`SunoIdempotencyConflict`).
        """
        ...

    async def get_account(self, token: str) -> SunoAccount: ...

    async def list_voices(
        self,
        token: str,
        *,
        collection: VoiceCollection,
        cursor: str | None,
        limit: int,
        query: str | None,
    ) -> VoicePage:
        """The user's Suno voices; ``query`` matches a name, or a voice's id."""
        ...

    def open_stream(
        self, token: str, song_id: str, *, range_header: str | None
    ) -> AbstractAsyncContextManager[SunoStream]:
        """The song's audio, playable once Suno is producing it. The token goes to Suno's API
        only: it never follows a redirect.

        Raises (on entering):
            SunoError: As every other method; the stream is open only once this succeeds.
        """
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
