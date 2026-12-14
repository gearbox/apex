"""Re-check of every studio string after normalization (RD6).

msgspec enforces ``max_length`` on the **raw** request. Normalization (NFC) can then *expand* a
value: composition exclusions such as U+0958 decompose to two code points and U+FB2C to three, and
never recompose. A value that was within its limit on the wire can therefore leave normalization
past it — and be stored (unreadable versions, silently truncated array columns, 500s).

:func:`collect_text_issues` closes that gap with **one generic walker** over
``msgspec.inspect.type_info``: the limits already declared on the wire Structs are the *only*
source, so they cannot drift from a second copy. Every violating value yields one
:class:`DocumentIssue` (``too_long_after_normalization``) at its wire path, collected together
with the other validation issues (P1-6). Lengths are counted in code points, like msgspec does.

The same pass refuses U+0000 (``invalid_character``) in **every** string, with or without a
declared limit: PostgreSQL stores it in neither ``text`` nor ``jsonb``. The API already refuses a
request that carries one (``src/api/security/nul_characters.py``); this covers the text the
**server** builds, which never was a request: model output (planner runs, memory drafts) and
aligner output.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Final, Literal

import msgspec
import msgspec.inspect as mi

from src.core.enums import MediaFormat
from src.core.suno import (
    SUNO_MODEL_PATTERN as _CORE_SUNO_MODEL_PATTERN,
)
from src.core.suno import (
    SUNO_VARIETY_MAX as _CORE_SUNO_VARIETY_MAX,
)
from src.studio.errors import DocumentIssue

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "ARTWORK_CONTENT_TYPES",
    "ARTWORK_DISTRIBUTION_EDGE",
    "ARTWORK_MIN_EDGE",
    "AUDIO_LABEL_MAX",
    "CAST_APPEARANCE_MAX",
    "CAST_DESCRIPTION_MAX",
    "CAST_LABEL_MAX",
    "CAST_LOOK_NAME_MAX",
    "CAST_NAME_MAX",
    "CHAT_MESSAGE_MAX",
    "CHAT_REFUSAL_SENTINEL",
    "CHAT_SENTINEL_BUFFER",
    "CHAT_TITLE_MAX",
    "CHAT_WINDOW_BUDGET",
    "CHAT_WINDOW_MESSAGES",
    "DELIVERY_ITEM_MAX",
    "DISCOGRAPHY_BUDGET",
    "DISCOGRAPHY_TITLES_MAX",
    "INVALID_CHARACTER",
    "MAX_ACTIVE_MEMORIES_PER_ARTIST",
    "MAX_AUDIO_VERSIONS_PER_TRACK",
    "MAX_CAST_LOOKS",
    "MAX_CAST_MEMBERS_PER_OWNER",
    "MAX_CAST_REFERENCES",
    "MAX_CHATS_PER_ARTIST",
    "MAX_MESSAGES_PER_CHAT",
    "MAX_RELEASES_PER_TRACK",
    "MAX_STORYBOARDS_PER_AUDIO",
    "MAX_SUNO_SONGS_PER_TRACK",
    "MAX_TIMELINES_PER_AUDIO",
    "MEMORY_BODY_MAX",
    "MEMORY_CONTEXT_BUDGET",
    "MEMORY_IMAGERY_MAX",
    "MEMORY_IMAGE_MAX",
    "MEMORY_THEMES_MAX",
    "MEMORY_THEME_MAX",
    "MEMORY_TITLE_MAX",
    "OUT_OF_RANGE",
    "RELEASE_LABEL_MAX",
    "RELEASE_NOTE_MAX",
    "RELEASE_URL_MAX",
    "SECTION_LABEL_MAX",
    "STORYBOARD_MAX_BYTES",
    "STORYBOARD_MAX_SHOTS",
    "STORYBOARD_SHOT_MAX_MS",
    "STORYBOARD_SHOT_MIN_MS",
    "STYLE_ITEM_MAX",
    "SUNO_CLIP_TITLE_MAX",
    "SUNO_CONTROL_DECIMALS",
    "SUNO_MODEL_PATTERN",
    "SUNO_SONGS_PER_GENERATION",
    "SUNO_VARIETY_MAX",
    "TAKE_MAX_REFERENCES",
    "TAKE_MAX_SHOTS_PER_REQUEST",
    "TAKE_PROMPT_MAX_CHARS",
    "TOO_LONG",
    "TOO_MANY",
    "TRACK_CAPTION_MAX",
    "TRACK_STORY_MAX",
    "collect_count_issues",
    "collect_range_issues",
    "collect_text_issues",
    "round_control",
]

TOO_LONG: Final = "too_long_after_normalization"
"""Issue code: a value is within its wire limit as sent, but past it once normalized."""

INVALID_CHARACTER: Final = "invalid_character"
"""Issue code: a string holds U+0000, which PostgreSQL cannot store."""

TOO_MANY: Final = "too_many_items"
"""Issue code: a list or tuple holds more items than its declared ``max_length``."""

OUT_OF_RANGE: Final = "out_of_range"
"""Issue code: an integer is outside its declared ``ge`` / ``le`` / ``gt`` / ``lt`` bounds."""

MEMORY_TITLE_MAX: Final = 120
"""Characters in an artist memory's title (a single line)."""
MEMORY_BODY_MAX: Final = 2_000
"""Characters in an artist memory's body."""
MEMORY_THEMES_MAX: Final = 12
"""Themes per memory."""
MEMORY_THEME_MAX: Final = 60
"""Characters in one theme."""
MEMORY_IMAGERY_MAX: Final = 20
"""Imagery items per memory."""
MEMORY_IMAGE_MAX: Final = 120
"""Characters in one imagery item."""
MAX_ACTIVE_MEMORIES_PER_ARTIST: Final = 200
"""Active memories one artist can hold (``409 memory_limit_reached``)."""
MEMORY_CONTEXT_BUDGET: Final = 12_000
"""Characters of artist memories one run may send to the model, as rendered into the prompt."""

# -- artist chat (S1-P2c) ---------------------------------------------------------------------

CHAT_TITLE_MAX: Final = 120
"""Characters in a chat's title (a single line)."""
CHAT_MESSAGE_MAX: Final = 4_000
"""Characters in one user message."""
MAX_MESSAGES_PER_CHAT: Final = 200
"""Messages (both roles) one chat holds; then a new chat is started (``409 chat_full``)."""
MAX_CHATS_PER_ARTIST: Final = 50
"""Chats one artist holds (``409 chat_limit_reached``)."""
CHAT_WINDOW_MESSAGES: Final = 20
"""Most messages of a chat's history (the new user message included) one reply is given."""
CHAT_WINDOW_BUDGET: Final = 16_000
"""Characters of history (the new message included) one reply is given."""
DISCOGRAPHY_BUDGET: Final = 6_000
"""Characters of the artist's own tracks a chat reply is given, as rendered into the prompt."""
DISCOGRAPHY_TITLES_MAX: Final = 30
"""Track titles listed in the discography block."""
CHAT_REFUSAL_SENTINEL: Final = "⟦declined⟧"
"""What the model answers, and nothing else, when answering would break the content rules."""
CHAT_SENTINEL_BUFFER: Final = 32
"""Characters of a reply held back before the first delta is published, so a refusal never
reaches the client and is then retracted."""

# -- cast (S1-P3) -----------------------------------------------------------------------------

MAX_CAST_MEMBERS_PER_OWNER: Final = 50
"""Cast members one user holds per product (``409 cast_limit_reached``, a soft cap)."""
MAX_AUDIO_VERSIONS_PER_TRACK: Final = 20
"""Audio versions one track holds (a hard cap, counted under the track lock; S2a-8)."""
MAX_RELEASES_PER_TRACK: Final = 50
"""Release records one track holds (a hard cap, counted under the track lock; M3)."""
RELEASE_LABEL_MAX: Final = 80
"""Characters in a track release's label."""
RELEASE_NOTE_MAX: Final = 1_000
"""Characters in a track release's private note."""
RELEASE_URL_MAX: Final = 2_048
"""Characters in a track release URL."""
TRACK_CAPTION_MAX: Final = 140
"""Characters in a track's caption (SoundCloud's caption limit)."""
TRACK_STORY_MAX: Final = 4_000
"""Characters in a track's story (SoundCloud's description limit)."""
ARTWORK_MIN_EDGE: Final = 800
"""Smallest accepted artwork edge in pixels (SoundCloud's recommendation)."""
ARTWORK_DISTRIBUTION_EDGE: Final = 3_000
"""Edge from which artwork meets the digital-store minimum (``distribution_ready``)."""
ARTWORK_CONTENT_TYPES: Final = frozenset(
    {MediaFormat.JPEG.content_type, MediaFormat.PNG.content_type}
)
"""Content types accepted for Studio artwork."""
AUDIO_LABEL_MAX: Final = 60
"""Characters in an audio version's label."""
MAX_TIMELINES_PER_AUDIO: Final = 50
"""Realized timeline versions one audio version holds (a hard cap, counted under the track lock;
S3-2)."""
MAX_SUNO_SONGS_PER_TRACK: Final = 100
"""Suno song versions one track holds, counting the songs queued generations will make
(``409 suno_song_limit_reached``; a hard cap, counted under the track lock; SG-9)."""
SUNO_SONGS_PER_GENERATION: Final = 2
"""Songs one Suno generation makes."""
SUNO_CLIP_TITLE_MAX: Final = 256
"""Characters in a Suno song title: the most Suno takes, and what a song version stores."""
STYLE_ITEM_MAX: Final = 1000
"""Maximum characters in one style or avoid item; Suno's complete text box is 1000 characters."""
DELIVERY_ITEM_MAX: Final = 200
"""Maximum characters in one delivery item."""
SECTION_LABEL_MAX: Final = 60
"""Maximum characters in a plan section's optional label."""
SUNO_MODEL_PATTERN: Final = _CORE_SUNO_MODEL_PATTERN
"""Accepted Suno model identifier format."""
SUNO_CONTROL_DECIMALS: Final = 2
"""Precision of Suno sliders, which are displayed as whole percentages."""


def round_control(value: float) -> float:
    """Suno's slider precision; ``-0.0`` becomes ``0.0`` so equal values hash the same."""
    return round(value, SUNO_CONTROL_DECIMALS) + 0.0


SUNO_VARIETY_MAX: Final = _CORE_SUNO_VARIETY_MAX
"""Largest Suno variety control value."""
MAX_CAST_REFERENCES: Final = 12
"""Reference images one cast member holds (a hard cap, counted under the member lock)."""
MAX_CAST_LOOKS: Final = 12
"""Named looks one cast member holds (a hard cap, counted under the member lock)."""
CAST_NAME_MAX: Final = 100
"""Characters in a cast member's name."""
CAST_LABEL_MAX: Final = 40
"""Characters in a reference's label."""
CAST_LOOK_NAME_MAX: Final = 60
"""Characters in a look's name."""
CAST_APPEARANCE_MAX: Final = 320
"""Characters in a cast member's appearance descriptor (a prompt fragment from S4 on)."""
CAST_DESCRIPTION_MAX: Final = 2_000
"""Characters in a cast member's free-form description."""

type _Check = Literal["text", "count", "range"]


@functools.cache
def _struct_type(cls: type[msgspec.Struct]) -> mi.StructType:
    """The (immutable) ``msgspec.inspect`` description of ``cls``; built once per class."""
    info = mi.type_info(cls)
    assert isinstance(info, mi.StructType)  # noqa: S101 — type_info of a Struct is a StructType
    return info


def collect_text_issues(value: msgspec.Struct, issues: list[DocumentIssue], path: str = "") -> None:
    """Check every string of the (normalized) values: no U+0000, and within the ``max_length``
    that ``type(value)`` declares for it.

    Args:
        value: A Struct holding *normalized* values. It is usually built with
            ``msgspec.structs.replace`` or a plain constructor, neither of which validates —
            which is the point: this is the validation they skipped.
        issues: Receives, in field order, one ``DocumentIssue(path, INVALID_CHARACTER)`` per
            string holding U+0000 and one ``DocumentIssue(path, TOO_LONG)`` per value past its
            limit (a value can be both). Paths never carry text. Nothing is raised, so the caller
            can report them with all other issues.
        path: Prefix of every reported path (the wire path of ``value``; ``""`` for the root).
    """
    _walk(value, _struct_type(type(value)), path, issues, check="text")


def collect_count_issues(
    value: msgspec.Struct, issues: list[DocumentIssue], path: str = ""
) -> None:
    """Re-check every array ``max_length`` declared on ``type(value)`` (the item *counts*).

    Normalization never changes how many items a request holds, so a document that came off the
    wire needs no such check. A document **built in code** (the Suno importer) skips msgspec's
    decoding altogether and must not be able to store more tags or sections than the schema
    allows. The same walker, the same single source of limits; one ``DocumentIssue(path,
    TOO_MANY)`` per offending array, at the array's own path.
    """
    _walk(value, _struct_type(type(value)), path, issues, check="count")


def collect_range_issues(
    value: msgspec.Struct, issues: list[DocumentIssue], path: str = ""
) -> None:
    """Re-check every integer bound declared on ``type(value)`` (``ge`` / ``le`` / ``gt`` / ``lt``).

    Like :func:`collect_count_issues` this is for a document **built in code** (the planner's
    output), which never went through msgspec's decoding: a ``tempo_bpm`` of 9000 or a section
    ``duration_seconds`` of 0 must not reach storage because nothing enforced the wire limit.
    One ``DocumentIssue(path, OUT_OF_RANGE)`` per offending integer.
    """
    _walk(value, _struct_type(type(value)), path, issues, check="range")


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _walk(
    value: object, info: mi.Type, path: str, issues: list[DocumentIssue], *, check: _Check
) -> None:
    # PATCH fields: ``type_info`` drops ``UnsetType`` from the declared type, so an unset field
    # reports a bare ``StrType`` / ``ListType``. Skip it by identity *before* any type dispatch.
    if value is msgspec.UNSET or value is None:
        return
    match info:
        case mi.UnionType(types=branches):
            # Pick the branch the value actually is; walking every branch would check an
            # optional struct both as ``None`` and as itself.
            branch = _branch_for(value, branches)
            if branch is not None:
                _walk(value, branch, path, issues, check=check)
        case mi.StructType(fields=fields):
            for field in fields:
                _walk(
                    getattr(value, field.name),
                    field.type,
                    _join(path, field.encode_name),
                    issues,
                    check=check,
                )
        case mi.StrType(max_length=limit):
            if check == "text" and isinstance(value, str):
                if "\x00" in value:
                    issues.append(DocumentIssue(path, INVALID_CHARACTER))
                if limit is not None and len(value) > limit:
                    issues.append(DocumentIssue(path, TOO_LONG))
        case mi.IntType(ge=ge, le=le, gt=gt, lt=lt):
            if check == "range" and isinstance(value, int) and not isinstance(value, bool):
                below = (ge is not None and value < ge) or (gt is not None and value <= gt)
                above = (le is not None and value > le) or (lt is not None and value >= lt)
                if below or above:
                    issues.append(DocumentIssue(path, OUT_OF_RANGE))
        case (
            mi.ListType(item_type=item, max_length=limit)
            | mi.VarTupleType(item_type=item, max_length=limit)
        ):
            if isinstance(value, list | tuple):
                if check == "count" and limit is not None and len(value) > limit:
                    issues.append(DocumentIssue(path, TOO_MANY))
                for index, element in enumerate(value):
                    _walk(element, item, f"{path}[{index}]", issues, check=check)
        case _:
            # int / UUID / enum / bool / ...: untouched by normalization.
            return


def _branch_for(value: object, branches: Iterable[mi.Type]) -> mi.Type | None:
    """The union member that describes ``value`` at runtime (``None`` when none does)."""
    for branch in branches:
        match branch:
            case mi.StrType():
                if isinstance(value, str):
                    return branch
            case mi.IntType():
                if isinstance(value, int) and not isinstance(value, bool):
                    return branch
            case mi.StructType(cls=cls):
                if isinstance(value, cls):
                    return branch
            case mi.ListType() | mi.VarTupleType():
                if isinstance(value, list | tuple):
                    return branch
            case _:
                continue
    return None


# -- storyboards (S4a) -----------------------------------------------------------------------

STORYBOARD_SHOT_MIN_MS: Final = 500
STORYBOARD_SHOT_MAX_MS: Final = 30_000
STORYBOARD_MAX_SHOTS: Final = 300
STORYBOARD_MAX_BYTES: Final = 256 * 1024
MAX_STORYBOARDS_PER_AUDIO: Final = 50

# -- shot takes (S4b) ---------------------------------------------------------------------------
TAKE_PROMPT_MAX_CHARS: Final = 4096
"""The longest video prompt a take sends (Wan's own limit, ``ModelMeta.max_prompt_length``)."""
TAKE_MAX_REFERENCES: Final = 8
"""Wan's reference-to-video takes at most this many images; a shot's cast shares them (S4b-9)."""
TAKE_MAX_SHOTS_PER_REQUEST: Final = 300
"""Most shots one render request may name (a storyboard holds at most this many)."""
