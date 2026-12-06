"""Pure validation, normalization and hashing of studio documents.

Every function here is free of I/O. Validation **collects all issues** and raises one
:class:`StudioDocumentInvalid` (P1-6); a document that passes is returned as a *normalized copy*
— the form that is stored and hashed.

Normalization (P1-15): Unicode NFC, trim, collapse internal whitespace — for every tag, label and
line. Case-insensitive comparisons use ``str.casefold()`` (covers non-ASCII, e.g. Cyrillic).
Issue paths address the offending field (``sections[2].style.tags[1]``) and never contain text.

NFC can *expand* a value (U+0958 becomes 2 code points, U+FB2C 3), so every limit declared on the
wire Structs is **re-checked after normalization** (RD6, ``src/studio/constraints.py``):
limits are counted in code points of the normalized value.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from uuid import UUID  # noqa: TC003 — runtime: used in type hints evaluated by dataclass tools

import msgspec

from src.core.enums import StudioDocumentKind, StudioSectionKind
from src.studio.constraints import (
    SUNO_CONTROL_DECIMALS,
    collect_count_issues,
    collect_range_issues,
    collect_text_issues,
)
from src.studio.documents import (
    LyricLine,
    LyricsDocument,
    LyricsSection,
    PlanDocument,
    PlanSection,
    StyleSpec,
    SunoControls,
    SunoPlanOptions,
)
from src.studio.errors import DocumentIssue, StudioDocumentInvalid
from src.studio.section_names import is_header_text
from src.studio.tempo import tempo_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

__all__ = [
    "MAX_DOCUMENT_BYTES",
    "MAX_LYRICS_TEXT_CHARS",
    "MAX_TOTAL_DURATION_SECONDS",
    "NormalizedArtistStyle",
    "check_pair_compatible",
    "collect_artist_style",
    "content_hash",
    "is_instrumental",
    "normalize_artist_style",
    "normalize_block",
    "normalize_lyrics",
    "normalize_plan",
    "normalize_text",
    "normalize_tokens",
    "to_content",
    "validate_built_document",
]

MAX_TOTAL_DURATION_SECONDS: Final = 1800
"""Upper bound on the sum of a plan's planned section durations (30 minutes)."""

MAX_LYRICS_TEXT_CHARS: Final = 20_000
"""Upper bound on the total lyric text of one document, in code points, after normalization.

About 4x Suno's own lyrics box, so it never rejects anything Suno could take; the wire caps alone
(64 sections x 64 lines x 300 chars) would allow 1.2 M characters per version.
"""

MAX_DOCUMENT_BYTES: Final = 131_072
"""Upper bound on a normalized document as compact UTF-8 JSON (128 KiB), plans and lyrics alike.

Measured on ``msgspec.json.encode(normalized_document)`` — exactly what is hashed and stored.
Bounds storage per version: with the 500-version cap a track holds at most 64 MiB per kind.
"""

_RESERVED: Final = frozenset("[]")
"""Characters that would break Suno meta-tags ``[Verse]`` if they appeared inside one."""

_EMPTY: Final = "empty_after_normalization"

_INSTRUMENTAL_WORD: Final = "instrumental"
"""The descriptor the renderer writes for an instrumental section (``[Drop: instrumental]``)."""


def normalize_text(value: str) -> str:
    """NFC, trim and collapse internal whitespace (including newlines) to single spaces."""
    return " ".join(unicodedata.normalize("NFC", value).split())


def normalize_block(value: str | None) -> str | None:
    """Normalize multi-line free text: NFC, ``\\n`` line endings, trimmed; ``None`` when blank.

    Inner whitespace and line breaks are preserved — this is for prose (ideas, notes, persona),
    not for tokens.
    """
    if value is None:
        return None
    text = unicodedata.normalize("NFC", value).replace("\r\n", "\n").replace("\r", "\n").strip()
    return text or None


def _has_reserved(value: str) -> bool:
    return any(ch in _RESERVED for ch in value)


def normalize_tokens(
    values: Iterable[str],
    path: str,
    issues: list[DocumentIssue],
    *,
    check_reserved: bool,
    check_duplicates: bool = True,
) -> tuple[str, ...]:
    """Normalize a list of short tokens, recording empty / reserved / duplicate issues."""
    result: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(values):
        item_path = f"{path}[{index}]"
        value = normalize_text(raw)
        if not value:
            issues.append(DocumentIssue(item_path, _EMPTY))
        else:
            if check_reserved and _has_reserved(value):
                issues.append(DocumentIssue(item_path, "reserved_characters"))
            if check_duplicates:
                key = value.casefold()
                if key in seen:
                    issues.append(DocumentIssue(item_path, "duplicate_tag"))
                seen.add(key)
        result.append(value)
    return tuple(result)


def _normalize_tag_pair(
    tags: Sequence[str],
    avoid: Sequence[str],
    tags_path: str,
    avoid_path: str,
    issues: list[DocumentIssue],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Normalize a (tags, avoid) pair and flag tags that appear in both."""
    norm_tags = normalize_tokens(tags, tags_path, issues, check_reserved=True)
    norm_avoid = normalize_tokens(avoid, avoid_path, issues, check_reserved=True)
    wanted = {tag.casefold() for tag in norm_tags if tag}
    issues.extend(
        DocumentIssue(f"{avoid_path}[{index}]", "tag_conflict")
        for index, tag in enumerate(norm_avoid)
        if tag and tag.casefold() in wanted
    )
    return norm_tags, norm_avoid


def _normalize_style(style: StyleSpec, path: str, issues: list[DocumentIssue]) -> StyleSpec:
    tags, avoid = _normalize_tag_pair(
        style.tags, style.avoid, f"{path}.tags", f"{path}.avoid", issues
    )
    return StyleSpec(tags=tags, avoid=avoid)


def _flag_reserved_descriptors(
    values: Sequence[str], path: str, issues: list[DocumentIssue]
) -> None:
    """Flag a (normalized) section descriptor that spells the ``instrumental`` cue.

    The cue is the section's ``instrumental`` flag in a Suno header; a tag with that word would be
    indistinguishable from it when the header is read back, so the flag is the only way to say it.
    """
    issues.extend(
        DocumentIssue(f"{path}[{index}]", "reserved_descriptor")
        for index, value in enumerate(values)
        if value.casefold() == _INSTRUMENTAL_WORD
    )


def _flag_reserved_tempo_tags(
    values: Sequence[str], path: str, issues: list[DocumentIssue]
) -> None:
    """Flag a (normalized) tag that the Suno importer would read as the tempo.

    The tempo lives in ``tempo_bpm`` only (:mod:`src.studio.tempo`): a Style item like ``80 BPM``
    is read back as the tempo, so as a tag it would not survive an export -> import round trip.
    Only the lists that are rendered into the Style box are checked (the plan's global tags and
    an artist's ``style_tags``); nothing reads a tempo from section tags, delivery or an avoid
    list. Out-of-range values (``300 BPM``) are ordinary tags.
    """
    issues.extend(
        DocumentIssue(f"{path}[{index}]", "reserved_tempo_tag")
        for index, value in enumerate(values)
        if tempo_of(value) is not None
    )


def _check_document_size(
    document: PlanDocument | LyricsDocument, issues: list[DocumentIssue]
) -> None:
    """Flag a *normalized* document whose compact JSON exceeds :data:`MAX_DOCUMENT_BYTES`.

    The issue is collected with the others (P1-6), never raised on its own, and its path is the
    document root (``""``) — it belongs to no single field.
    """
    if len(msgspec.json.encode(document)) > MAX_DOCUMENT_BYTES:
        issues.append(DocumentIssue("", "document_too_large"))


def is_instrumental(section: PlanSection) -> bool:
    """A section that must not carry lyrics."""
    return section.instrumental or section.kind is StudioSectionKind.INSTRUMENTAL


def normalize_plan(plan: PlanDocument) -> PlanDocument:
    """Validate and normalize a plan.

    Args:
        plan: A plan that already passed msgspec's wire constraints.

    Returns:
        The normalized copy (what gets stored and hashed).

    Raises:
        StudioDocumentInvalid: With every issue found (empty text, duplicate section ids or
            tags, tag conflicts, reserved characters, a section delivery / tag spelling
            ``instrumental`` (``reserved_descriptor``), a global tag the importer would read as the
            tempo (``reserved_tempo_tag``), total duration over the cap, a value that
            normalization pushed past its declared limit, and a normalized document above
            :data:`MAX_DOCUMENT_BYTES`).
    """
    issues: list[DocumentIssue] = []

    title = normalize_text(plan.title)
    if not title:
        issues.append(DocumentIssue("title", _EMPTY))

    references = normalize_tokens(
        plan.references, "references", issues, check_reserved=False, check_duplicates=False
    )
    global_style = _normalize_style(plan.global_style, "global_style", issues)
    _flag_reserved_tempo_tags(global_style.tags, "global_style.tags", issues)

    suno: SunoPlanOptions | None = None
    if plan.suno is not None:
        controls = SunoControls(
            weirdness=(
                round(plan.suno.controls.weirdness, SUNO_CONTROL_DECIMALS)
                if plan.suno.controls.weirdness is not None
                else None
            ),
            style_influence=(
                round(plan.suno.controls.style_influence, SUNO_CONTROL_DECIMALS)
                if plan.suno.controls.style_influence is not None
                else None
            ),
            variety=plan.suno.controls.variety,
        )
        if plan.instrumental and plan.suno.vocal_gender is not None:
            issues.append(DocumentIssue("suno.vocal_gender", "vocals_on_instrumental"))
        if (
            plan.suno.model is not None
            or plan.suno.vocal_gender is not None
            or controls.weirdness is not None
            or controls.style_influence is not None
            or controls.variety is not None
        ):
            suno = SunoPlanOptions(
                model=plan.suno.model,
                vocal_gender=plan.suno.vocal_gender,
                controls=controls,
            )

    sections: list[PlanSection] = []
    seen_ids: set[UUID] = set()
    total_duration = 0
    for index, section in enumerate(plan.sections):
        base = f"sections[{index}]"
        if section.id in seen_ids:
            issues.append(DocumentIssue(f"{base}.id", "duplicate_section_id"))
        seen_ids.add(section.id)

        label: str | None = None
        if section.label is not None:
            label = normalize_text(section.label)
            if not label:
                issues.append(DocumentIssue(f"{base}.label", _EMPTY))
            elif _has_reserved(label):
                issues.append(DocumentIssue(f"{base}.label", "reserved_characters"))

        style = _normalize_style(section.style, f"{base}.style", issues)
        delivery = normalize_tokens(
            section.delivery, f"{base}.delivery", issues, check_reserved=True
        )
        _flag_reserved_descriptors(delivery, f"{base}.delivery", issues)
        _flag_reserved_descriptors(style.tags, f"{base}.style.tags", issues)
        sections.append(
            PlanSection(
                id=section.id,
                kind=section.kind,
                label=label,
                duration_seconds=section.duration_seconds,
                style=style,
                delivery=delivery,
                instrumental=section.instrumental,
                notes=normalize_block(section.notes),
            )
        )
        total_duration += section.duration_seconds or 0

    if total_duration > MAX_TOTAL_DURATION_SECONDS:
        issues.append(DocumentIssue("sections", "total_duration_exceeded"))

    normalized = PlanDocument(
        title=title,
        idea=normalize_block(plan.idea),
        tempo_bpm=plan.tempo_bpm,
        instrumental=plan.instrumental,
        global_style=global_style,
        references=references,
        sections=tuple(sections),
        suno=suno,
    )
    collect_text_issues(normalized, issues)
    _check_document_size(normalized, issues)
    if issues:
        raise StudioDocumentInvalid(tuple(issues))
    return normalized


def check_pair_compatible(plan: PlanDocument, lyrics: LyricsDocument) -> tuple[DocumentIssue, ...]:
    """The plan-dependent part of lyrics validation.

    Used on create, by make-current / set-current and by export: the track's current
    (plan, lyrics) pair must never violate it.

    Returns:
        ``unknown_section`` for lyrics sections the plan does not have,
        ``instrumental_section_has_lines`` for lyrics on an instrumental plan section, and one
        ``instrumental_plan_has_lines`` (path ``sections``) when the plan itself is instrumental
        and the lyrics have any line at all. Empty when the pair is compatible.
    """
    by_id = {section.id: section for section in plan.sections}
    issues: list[DocumentIssue] = []
    if plan.instrumental and any(section.lines for section in lyrics.sections):
        issues.append(DocumentIssue("sections", "instrumental_plan_has_lines"))
    for index, lyrics_section in enumerate(lyrics.sections):
        plan_section = by_id.get(lyrics_section.section_id)
        if plan_section is None:
            issues.append(DocumentIssue(f"sections[{index}].section_id", "unknown_section"))
        elif is_instrumental(plan_section):
            issues.append(DocumentIssue(f"sections[{index}]", "instrumental_section_has_lines"))
    return tuple(issues)


def normalize_lyrics(lyrics: LyricsDocument, plan: PlanDocument) -> LyricsDocument:
    """Validate lyrics against the plan they are based on and normalize them.

    Args:
        lyrics: Lyrics that already passed msgspec's wire constraints.
        plan: The (already normalized) plan the lyrics are based on.

    Returns:
        The normalized copy.

    Raises:
        StudioDocumentInvalid: With every issue found, including ``reserved_delivery_tag`` (a
            line's delivery that would read back as a section header), ``lyrics_too_long`` (total
            normalized line text above :data:`MAX_LYRICS_TEXT_CHARS` code points),
            ``too_long_after_normalization`` (one value past its declared limit once normalized)
            and ``document_too_large`` (normalized document above :data:`MAX_DOCUMENT_BYTES`).
    """
    issues: list[DocumentIssue] = []

    if lyrics.line_syllables is not None and lyrics.line_syllables.min > lyrics.line_syllables.max:
        issues.append(DocumentIssue("line_syllables", "syllable_range_inverted"))

    sections: list[LyricsSection] = []
    seen: set[UUID] = set()
    total_chars = 0
    for index, section in enumerate(lyrics.sections):
        base = f"sections[{index}]"
        if section.section_id in seen:
            issues.append(DocumentIssue(f"{base}.section_id", "duplicate_section"))
        seen.add(section.section_id)

        lines: list[LyricLine] = []
        for line_index, line in enumerate(section.lines):
            line_base = f"{base}.lines[{line_index}]"
            text = normalize_text(line.text)
            total_chars += len(text)
            if not text:
                issues.append(DocumentIssue(f"{line_base}.text", _EMPTY))
            elif _has_reserved(text):
                issues.append(DocumentIssue(f"{line_base}.text", "reserved_characters"))
            delivery = normalize_tokens(
                line.delivery, f"{line_base}.delivery", issues, check_reserved=True
            )
            if delivery and is_header_text(", ".join(delivery)):
                # Written as ``[<delivery>]`` it would read back as a section header.
                issues.append(DocumentIssue(f"{line_base}.delivery", "reserved_delivery_tag"))
            lines.append(LyricLine(text=text, delivery=delivery))
        sections.append(LyricsSection(section_id=section.section_id, lines=tuple(lines)))

    if total_chars > MAX_LYRICS_TEXT_CHARS:
        issues.append(DocumentIssue("sections", "lyrics_too_long"))

    normalized = LyricsDocument(
        language=lyrics.language, line_syllables=lyrics.line_syllables, sections=tuple(sections)
    )
    collect_text_issues(normalized, issues)
    issues.extend(check_pair_compatible(plan, normalized))
    _check_document_size(normalized, issues)
    if issues:
        raise StudioDocumentInvalid(tuple(issues))
    return normalized


@dataclass(frozen=True, slots=True)
class NormalizedArtistStyle:
    """The validated, exportable parts of an artist (plus the planner-only references)."""

    style_tags: tuple[str, ...]
    global_avoid: tuple[str, ...]
    aesthetic_references: tuple[str, ...]


def collect_artist_style(
    *,
    style_tags: Sequence[str],
    global_avoid: Sequence[str],
    aesthetic_references: Sequence[str] = (),
    issues: list[DocumentIssue],
) -> NormalizedArtistStyle:
    """Validate an artist's tag lists like a ``StyleSpec``, appending to ``issues`` (never raises).

    A ``style_tags`` item that reads as a tempo is ``reserved_tempo_tag`` (the plan's ``tempo_bpm``
    is the only place for one); ``global_avoid`` is not checked.

    The returned value is best-effort when ``issues`` grew; callers must check before using it.
    """
    tags, avoid = _normalize_tag_pair(
        style_tags, global_avoid, "style_tags", "global_avoid", issues
    )
    _flag_reserved_tempo_tags(tags, "style_tags", issues)
    references = normalize_tokens(
        aesthetic_references,
        "aesthetic_references",
        issues,
        check_reserved=False,
        check_duplicates=False,
    )
    return NormalizedArtistStyle(
        style_tags=tags, global_avoid=avoid, aesthetic_references=references
    )


def normalize_artist_style(
    *,
    style_tags: Sequence[str],
    global_avoid: Sequence[str],
    aesthetic_references: Sequence[str] = (),
) -> NormalizedArtistStyle:
    """Validate an artist's tag lists like a ``StyleSpec`` (``style_tags`` vs ``global_avoid``).

    Raises:
        StudioDocumentInvalid: With every issue found (paths ``style_tags[i]`` etc.).
    """
    issues: list[DocumentIssue] = []
    style = collect_artist_style(
        style_tags=style_tags,
        global_avoid=global_avoid,
        aesthetic_references=aesthetic_references,
        issues=issues,
    )
    if issues:
        raise StudioDocumentInvalid(tuple(issues))
    return style


def validate_built_document[D: PlanDocument | LyricsDocument](
    document: D, normalize: Callable[[D], D]
) -> tuple[D | None, tuple[DocumentIssue, ...]]:
    """Validate a document **built in code** exactly as a user-submitted one is validated.

    A document the server assembles itself (the Suno importer, a planner run) skips msgspec's wire
    validation, so what that would have enforced is checked here: array sizes
    (:func:`~src.studio.constraints.collect_count_issues`) and integer bounds
    (:func:`~src.studio.constraints.collect_range_issues`), together with everything ``normalize``
    reports (empty / reserved / duplicate values, caps, lengths after NFC). One shared sequence, so
    the importer and the planner can never drift from each other or from the wire rules.

    Args:
        document: The document as built.
        normalize: ``normalize_plan``, or ``normalize_lyrics`` bound to its plan.

    Returns:
        ``(normalized, ())`` when valid; ``(None, issues)`` with **every** issue otherwise. Never
        raises for validation.
    """
    issues: list[DocumentIssue] = []
    collect_count_issues(document, issues)
    collect_range_issues(document, issues)
    normalized: D | None = None
    try:
        normalized = normalize(document)
    except StudioDocumentInvalid as exc:
        issues.extend(exc.issues)
    if issues:
        return None, tuple(issues)
    return normalized, ()


def to_content(document: PlanDocument | LyricsDocument) -> dict[str, object]:
    """The JSONB form of a normalized document.

    Goes through the JSON encoder so the result is exactly what PostgreSQL will hand back
    (lists, not tuples; UUIDs and enums as strings) — what is written equals what is read.
    """
    content = msgspec.json.decode(msgspec.json.encode(document))
    assert isinstance(content, dict)  # noqa: S101 — a Struct always encodes to an object
    return content


def content_hash(
    kind: StudioDocumentKind,
    based_on_plan_version_id: UUID | None,
    document: PlanDocument | LyricsDocument,
) -> str:
    """Stable identity of a version's content: ``sha256(kind \\n based_on \\n canonical-json)``.

    ``based_on_plan_version_id`` is part of the hash because the same lyrics text over a
    different plan is a different version. ``document`` must already be normalized.
    """
    head = f"{kind.value}\n{based_on_plan_version_id or ''}\n".encode()
    return hashlib.sha256(head + msgspec.json.encode(document)).hexdigest()
