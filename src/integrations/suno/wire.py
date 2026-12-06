"""Suno's REST answers, decoded **strictly** into Structs with only the fields we read.

Suno publishes no REST schema and adds fields freely, so unknown fields are ignored, but every field
we read has its exact type and, unless noted, must be present. A missing or mistyped one is
``suno_unavailable``: the adapter never guesses.

Where the shapes come from (Suno publishes none):

* the library item, the download ``ok`` answer and the ``unavailable`` alignment: REST answers
  recorded on 2026-11-28 (``tests/fixtures/suno/``, text replaced);
* ``GET /audio/{id}`` was not recorded: Suno's tool definition for ``library-list`` says each item
  *is* the ``audio-retrieve`` object, so one Struct reads both;
* ``metadata.negative_style``: named by the ``audio-retrieve`` tool definition. The recorded item
  has none, so it is the one optional text field;
* aligned words: ``{word, start_s, end_s, success, p_align}``, as the locked decisions record them
  from the spike (SL-6);
* the download's ``processing`` answer was never observed, so only its ``status`` is read;
* recorded 2026-11-29 via the tool layer (the JSON the REST API answers behind Suno's MCP tools,
  S2b): the account usage, the voices page, the download's ``requires_credit`` (its
  ``credits_remaining``) and ``ok`` answers, and a clip while ``streaming`` (``song_url``; no
  ``duration`` yet);
* **from Suno's tool definitions, proven by the paid live test**
  (``tests/live/test_suno_generation_live.py``): the creation path ``POST /audio``, its
  ``Idempotency-Key`` header and ``Idempotency-Replayed`` answer header, the creation answer (the
  recorded tool answer ``{clip_ids, created_at, id, status}``), and the ``/audio/{id}/stream``
  route.

The opt-in live tests (``tests/live/test_suno_live.py``, ``test_suno_generation_live.py``) are what
check all of this against Suno.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from msgspec import Meta, Struct

__all__ = [
    "WireAccountPlan",
    "WireAccountUsage",
    "WireAlignment",
    "WireAnalysis",
    "WireCreation",
    "WireDownload",
    "WireErrorBody",
    "WireLibraryPage",
    "WireSong",
    "WireSongMetadata",
    "WireSunoAccount",
    "WireVoice",
    "WireVoicePage",
    "WireWord",
]

Timestamp = Annotated[datetime, Meta(tz=True)]


class WireControls(Struct, frozen=True, kw_only=True):
    style_influence: float | int | None = None
    weirdness: float | int | None = None
    # A non-integer is accepted at the wire boundary and dropped by the adapter, per SI-3.
    variety: int | float | None = None


class WireSongMetadata(Struct, frozen=True, kw_only=True):
    lyrics: str | None
    style: str | None
    duration: float | None = None
    """Required on a ``complete`` song (the adapter checks); an unfinished clip may lack it."""
    negative_style: str | None = None
    model: str | None = None
    controls: WireControls | None = None
    max_mode: bool | None = None


class WireSong(Struct, frozen=True, kw_only=True):
    id: Annotated[str, Meta(min_length=1)]
    title: str
    status: str
    created_at: Timestamp
    metadata: WireSongMetadata
    cover_image_url: str | None = None
    song_url: str | None = None
    """The song's page on suno.com (recorded 2026-11-29 on a clip while ``streaming``)."""


class WireLibraryPage(Struct, frozen=True, kw_only=True):
    items: list[WireSong]
    next_cursor: str | None


class WireWord(Struct, frozen=True, kw_only=True):
    word: str
    start_s: float
    end_s: float
    success: bool
    p_align: float | None = None


class WireAlignment(Struct, frozen=True, kw_only=True):
    status: Literal["complete", "processing", "unavailable"]
    words: list[WireWord]


class _WireBeat(Struct, frozen=True, kw_only=True):
    time_s: float
    bar_position: Annotated[int, Meta(ge=1)]


class _WireSection(Struct, frozen=True, kw_only=True):
    start_s: float
    end_s: float
    label: str


class WireAnalysis(Struct, frozen=True, kw_only=True):
    status: Literal["complete", "processing", "unavailable"]
    bpm: float | None = None
    time_signature: Annotated[int, Meta(ge=1, le=16)] | None = None
    key: str | None = None
    duration_s: float | None = None
    beats: tuple[_WireBeat, ...] | None = None
    sections: tuple[_WireSection, ...] | None = None


class WireDownload(Struct, frozen=True, kw_only=True):
    status: Literal["ok", "processing", "requires_credit"]
    url: str | None = None
    expires_at: Timestamp | None = None
    format: str | None = None
    """``url``, ``expires_at`` and ``format`` are required when ``status`` is ``ok``."""
    credits_remaining: int | None = None
    """The remaining download credits, with ``requires_credit`` (recorded 2026-11-29)."""


class WireCreation(Struct, frozen=True, kw_only=True):
    """``POST /audio``: the tool layer's ``{clip_ids, created_at, id, status}``; the REST path and
    the ``Idempotency-Key`` header are from the tool definition, proven by the paid live test."""

    id: Annotated[str, Meta(min_length=1)]
    status: str
    clip_ids: list[str] | None = None
    """Absent: the answer is the one clip ``id``."""


class WireAccountPlan(Struct, frozen=True, kw_only=True):
    name: str


class WireSunoAccount(Struct, frozen=True, kw_only=True):
    """``suno_account`` of the account usage (recorded 2026-11-29)."""

    plan: WireAccountPlan
    credits_remaining: int
    download_credits_remaining: int
    monthly_limit: int


class WireAccountUsage(Struct, frozen=True, kw_only=True):
    """``GET /account/usage`` (recorded 2026-11-29 via the tool layer)."""

    allowed_models: list[str]
    features: list[str]
    suno_account: WireSunoAccount


class WireVoice(Struct, frozen=True, kw_only=True):
    """One item of ``GET /voices`` (recorded 2026-11-29 via the tool layer)."""

    id: Annotated[str, Meta(min_length=1)]
    name: str
    is_owned: bool
    image_url: str | None = None


class WireVoicePage(Struct, frozen=True, kw_only=True):
    """``GET /voices``: the list key is ``voices`` (not ``items``), and the last page has no
    ``next_cursor`` (recorded 2026-11-29 via the tool layer)."""

    voices: list[WireVoice]
    next_cursor: str | None = None


class WireErrorBody(Struct, frozen=True, kw_only=True):
    """A refusal. Only the machine fields are read; the message text never is."""

    code: str | None = None
    reason: str | None = None
