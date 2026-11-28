"""Suno's lyric alignment placed onto a track's own lyric lines (SL-6). Pure: no I/O.

Suno returns **tokenizer pieces**, not words: a leading space starts a new word (``" deck"``),
punctuation and line breaks ride inside the next piece (``".\\nI"``, ``".\\n\\nEach"``,
``", one"``) and a word can be split across pieces (``" hu"`` + ``"ll"``). So the mapping:

1. **Rebuilds Suno's words and lines** from the pieces' text. A word lasts from the earliest start to
   the latest end of the pieces that gave it at least one letter or digit, so ``".\\nI"`` never
   stretches ``dark.`` to the time of ``I``. It is ``inferred`` when any of those pieces was not
   placed by Suno. A word without a letter or digit is not a word.
2. **Takes our lines in plan order** (S3-4a: the plan position of a line's section, then its index).
   Section headers and ``[delivery]`` rows are not lines in our model, so they never take part.
3. **Compares normalized text**: NFC, case-folded, letters and digits only, words joined by one
   space.
4. **Pairs lines** with ``difflib.SequenceMatcher`` over those keys: equal blocks pair one to one;
   inside a replaced block, the lines at the same position pair when their word-level ratio is at
   least :data:`LINE_MATCH_MIN_RATIO`. Repeated choruses pair in order, because the matcher is
   sequential.
5. **Matches words** inside a pair the same way (equal words only: a time is never moved onto a
   different word).
6. **Invents no time.** A word that starts before the word kept ahead of it ends is dropped; a line
   that starts before the line kept ahead of it (in plan order) ends, or runs past the audio, is
   dropped with its words. Nothing is shifted or trimmed.
7. **Times sections** from their kept lines; a section without one stays untimed.
8. **Validates** the result like any timeline. An issue here is a bug in this module.

Whatever is not matched stays untimed: the user reviews the result in the editor.
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Final

from src.studio.timeline import (
    LineSpan,
    SectionSpan,
    TimelineDocument,
    WordSpan,
    check_timeline_limits,
    normalize_timeline,
    validate_timeline,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from uuid import UUID

    from src.studio.documents import LyricsDocument, PlanDocument

__all__ = [
    "LINE_MATCH_MIN_RATIO",
    "AlignedPiece",
    "AlignmentMappingError",
    "AlignmentResult",
    "map_alignment",
]

LINE_MATCH_MIN_RATIO: Final = 0.6
"""How alike the words of two replaced lines must be for one to time the other."""

_WORD_TEXT_MAX: Final = 100
"""``WordSpan.text``'s limit."""
_LINE_WORDS_MAX: Final = 64
"""``LineSpan.words``' limit."""


@dataclass(frozen=True, slots=True)
class AlignedPiece:
    """One tokenizer piece of an aligner's output, with its span in milliseconds."""

    text: str = field(repr=False)
    start_ms: int
    end_ms: int
    success: bool
    """``False``: the aligner did not place the piece; its span is inferred."""


@dataclass(frozen=True, slots=True)
class AlignmentResult:
    document: TimelineDocument
    lines_timed: int
    lines_untimed: int
    """Lyric lines left without a time: unmatched, or dropped for overlapping."""
    words_dropped: int
    """Matched words whose time could not be kept."""


class AlignmentMappingError(Exception):
    """The mapping produced a timeline that does not validate: a bug here, never the user's."""

    def __init__(self, codes: tuple[str, ...]) -> None:
        super().__init__(", ".join(codes))
        self.codes = codes
        """The validation issue codes; never text."""


@dataclass(frozen=True, slots=True)
class _Word:
    """A word of either side: its text, its comparison key and - for Suno's - its span."""

    text: str
    key: str
    start_ms: int = 0
    end_ms: int = 0
    inferred: bool = False


@dataclass(frozen=True, slots=True)
class _Line:
    words: tuple[_Word, ...]

    @property
    def key(self) -> str:
        return " ".join(word.key for word in self.words)


@dataclass(frozen=True, slots=True)
class _OurLine:
    section_id: UUID
    line_index: int
    line: _Line


@dataclass(frozen=True, slots=True)
class _Timed:
    """One of our lines with the words that time it (never empty)."""

    ours: _OurLine
    words: tuple[_Word, ...]

    @property
    def start_ms(self) -> int:
        return self.words[0].start_ms

    @property
    def end_ms(self) -> int:
        return self.words[-1].end_ms


def map_alignment(
    pieces: Sequence[AlignedPiece],
    *,
    plan: PlanDocument,
    lyrics: LyricsDocument,
    duration_ms: int,
) -> AlignmentResult:
    """Time ``lyrics``' lines (and the plan's sections) from an aligner's pieces.

    Args:
        pieces: The aligner's pieces, in order, each with a positive-length span.
        plan: The plan the audio version links.
        lyrics: The lyrics it links, compatible with ``plan``.
        duration_ms: The audio version's duration.

    Returns:
        A normalized, valid timeline (possibly partial or empty) and what was left out.

    Raises:
        AlignmentMappingError: The result does not validate (a bug in this module, or a timeline
            past a size limit).
    """
    ours = _our_lines(plan, lyrics)
    theirs = _suno_lines(pieces)
    timed: list[_Timed] = []
    dropped = 0
    for our_index, their_index in _pair_lines(ours, theirs):
        matched = _match_words(ours[our_index].line, theirs[their_index])
        kept = _in_sequence(matched)
        dropped += len(matched) - len(kept)
        if kept:
            timed.append(_Timed(ours[our_index], kept))

    # Lines in plan order (the pairs already are): none may start before the one kept ahead of it
    # ends, or run past the audio.
    lines: list[_Timed] = []
    latest_end = 0
    for line in timed:
        if line.start_ms < latest_end or line.end_ms > duration_ms:
            dropped += len(line.words)
            continue
        lines.append(line)
        latest_end = line.end_ms

    sections, lines, lost = _sections(lines)
    dropped += lost

    spans: list[LineSpan] = []
    for line in lines:
        words = line.words[:_LINE_WORDS_MAX]
        dropped += len(line.words) - len(words)
        spans.append(
            LineSpan(
                section_id=line.ours.section_id,
                line_index=line.ours.line_index,
                start_ms=line.start_ms,
                end_ms=line.end_ms,
                words=tuple(
                    WordSpan(
                        text=word.text[:_WORD_TEXT_MAX],
                        start_ms=word.start_ms,
                        end_ms=word.end_ms,
                        inferred=word.inferred,
                    )
                    for word in words
                ),
            )
        )
    document = normalize_timeline(TimelineDocument(sections=tuple(sections), lines=tuple(spans)))
    issues = [
        *check_timeline_limits(document),
        *validate_timeline(document, duration_ms=duration_ms, plan=plan, lyrics=lyrics),
    ]
    if issues:
        raise AlignmentMappingError(tuple(sorted({issue.code for issue in issues})))
    return AlignmentResult(
        document=document,
        lines_timed=len(spans),
        lines_untimed=len(ours) - len(spans),
        words_dropped=dropped,
    )


# -- the two sides ---------------------------------------------------------------------------------


def _normalize(word: str) -> str:
    """The comparison key of a word: NFC, case-folded, letters and digits only."""
    return "".join(
        character
        for character in unicodedata.normalize("NFC", word).casefold()
        if character.isalnum()
    )


def _our_lines(plan: PlanDocument, lyrics: LyricsDocument) -> list[_OurLine]:
    """The lyric lines in plan order: each section's plan position, then the line's index."""
    by_section = {section.section_id: section for section in lyrics.sections}
    return [
        _OurLine(
            section_id=planned.id,
            line_index=index,
            line=_Line(
                tuple(
                    _Word(text=word, key=key)
                    for word in line.text.split()
                    if (key := _normalize(word))
                )
            ),
        )
        for planned in plan.sections
        if (section := by_section.get(planned.id)) is not None
        for index, line in enumerate(section.lines)
    ]


def _suno_lines(pieces: Sequence[AlignedPiece]) -> list[_Line]:
    """Suno's lines of words, rebuilt from its pieces; lines without a word are separators."""
    text = "".join(piece.text for piece in pieces)
    # For every character, the index of the piece it came from.
    origin = [index for index, piece in enumerate(pieces) for _ in piece.text]
    lines: list[_Line] = []
    offset = 0
    for raw_line in text.split("\n"):
        words = tuple(_words_of(raw_line, offset, origin, pieces))
        if words:
            lines.append(_Line(words))
        offset += len(raw_line) + 1
    return lines


def _words_of(
    line: str, offset: int, origin: Sequence[int], pieces: Sequence[AlignedPiece]
) -> Iterator[_Word]:
    """The words of one rebuilt line, which starts at ``offset`` of the whole text."""
    position = 0
    for raw in line.split():
        start = line.index(raw, position)
        position = start + len(raw)
        # Only the pieces that gave the word a letter or a digit say when it is sung.
        sources = [
            pieces[origin[offset + start + index]]
            for index, character in enumerate(raw)
            if character.isalnum()
        ]
        key = _normalize(raw)
        if not sources or not key:
            continue
        yield _Word(
            text=unicodedata.normalize("NFC", raw),
            key=key,
            start_ms=min(piece.start_ms for piece in sources),
            end_ms=max(piece.end_ms for piece in sources),
            inferred=any(not piece.success for piece in sources),
        )


# -- matching --------------------------------------------------------------------------------------


def _pair_lines(ours: Sequence[_OurLine], theirs: Sequence[_Line]) -> list[tuple[int, int]]:
    """``(our index, Suno index)`` pairs, in order."""
    matcher = SequenceMatcher(
        None,
        [our.line.key for our in ours],
        [line.key for line in theirs],
        autojunk=False,
    )
    pairs: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            # A line of punctuation only has an empty key, and no Suno line has one.
            pairs.extend(zip(range(i1, i2), range(j1, j2), strict=True))
        elif tag == "replace":
            pairs.extend(
                (i, j)
                for i, j in zip(range(i1, i2), range(j1, j2), strict=False)
                if _alike(ours[i].line, theirs[j])
            )
    return pairs


def _alike(first: _Line, second: _Line) -> bool:
    ratio = SequenceMatcher(
        None,
        [word.key for word in first.words],
        [word.key for word in second.words],
        autojunk=False,
    ).ratio()
    return bool(first.words) and ratio >= LINE_MATCH_MIN_RATIO


def _match_words(ours: _Line, theirs: _Line) -> list[_Word]:
    """Suno's words that match one of ours, in order."""
    matcher = SequenceMatcher(
        None,
        [word.key for word in ours.words],
        [word.key for word in theirs.words],
        autojunk=False,
    )
    return [
        theirs.words[block.b + step]
        for block in matcher.get_matching_blocks()
        for step in range(block.size)
    ]


def _in_sequence(words: Sequence[_Word]) -> tuple[_Word, ...]:
    """The words that start no earlier than the word kept ahead of them ends."""
    kept: list[_Word] = []
    latest_end = 0
    for word in words:
        if word.start_ms < latest_end or word.end_ms <= word.start_ms:
            continue
        kept.append(word)
        latest_end = word.end_ms
    return tuple(kept)


def _sections(lines: Sequence[_Timed]) -> tuple[list[SectionSpan], list[_Timed], int]:
    """The section spans of the kept lines, the lines that remain, and the words lost.

    ``lines`` are in plan order, so each section's lines are contiguous. A section that would
    overlap the one before it is dropped whole, with its lines. Lines kept above cannot make that
    happen; the check keeps the rule where the spans are made.
    """
    grouped: dict[UUID, list[_Timed]] = {}
    for line in lines:
        grouped.setdefault(line.ours.section_id, []).append(line)
    spans: list[SectionSpan] = []
    remaining: list[_Timed] = []
    lost = 0
    latest_end = 0
    for section_id, members in grouped.items():
        start, end = members[0].start_ms, members[-1].end_ms
        if start < latest_end:
            lost += sum(len(member.words) for member in members)
            continue
        spans.append(SectionSpan(section_id=section_id, start_ms=start, end_ms=end))
        remaining.extend(members)
        latest_end = end
    return spans, remaining, lost
