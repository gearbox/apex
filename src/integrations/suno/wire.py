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
* the download's ``processing`` and ``requires_credit`` answers were never observed, so only their
  ``status`` is read.

The opt-in live test (``tests/live/test_suno_live.py``) is what checks all of this against Suno.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from msgspec import Meta, Struct

__all__ = [
    "WireAlignment",
    "WireDownload",
    "WireErrorBody",
    "WireLibraryPage",
    "WireSong",
    "WireSongMetadata",
    "WireWord",
]

Timestamp = Annotated[datetime, Meta(tz=True)]


class WireSongMetadata(Struct, frozen=True, kw_only=True):
    lyrics: str | None
    style: str | None
    duration: float | None = None
    """Required on a ``complete`` song (the adapter checks); an unfinished clip may lack it."""
    negative_style: str | None = None


class WireSong(Struct, frozen=True, kw_only=True):
    id: Annotated[str, Meta(min_length=1)]
    title: str
    status: str
    created_at: Timestamp
    metadata: WireSongMetadata
    cover_image_url: str | None = None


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


class WireDownload(Struct, frozen=True, kw_only=True):
    status: Literal["ok", "processing", "requires_credit"]
    url: str | None = None
    expires_at: Timestamp | None = None
    format: str | None = None
    """``url``, ``expires_at`` and ``format`` are required when ``status`` is ``ok``."""


class WireErrorBody(Struct, frozen=True, kw_only=True):
    """A refusal. Only the machine fields are read; the message text never is."""

    code: str | None = None
    reason: str | None = None
