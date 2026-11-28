"""Suno's aligned pieces mapped onto our lyric lines (SL-6, SL-11.5). Pure.

The fixture's pieces have the shapes the spike saw (``" deck"``-style leading spaces, ``".\\nI"``,
``".\\n\\nCarry"``, ``", one"`` and a split ``" hu"`` + ``"ll"``), over invented text.
"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import msgspec
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.core.enums import StudioSectionKind
from src.studio.documents import (
    LyricLine,
    LyricsDocument,
    LyricsSection,
    PlanDocument,
    PlanSection,
)
from src.studio.importers import suno_alignment
from src.studio.importers.suno_alignment import (
    LINE_MATCH_MIN_RATIO,
    AlignedPiece,
    AlignmentMappingError,
    AlignmentResult,
    map_alignment,
)
from src.studio.timeline import (
    check_timeline_limits,
    normalize_timeline,
    timeline_content,
    validate_timeline,
)

pytestmark = pytest.mark.unit

_FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "suno" / "alignment_complete.json"
_DURATION = 92_400
_VERSE, _CHORUS, _BREAK, _CHORUS_2 = (UUID(int=n) for n in (1, 2, 3, 4))
_VERSE_LINES = (
    "The harbour lights are low tonight",
    "I count the boats from the dark.",
    "I know each hull, one by one.",
)
_CHORUS_LINES = ("Carry me over the water", "Carry me home")


def _fixture_pieces() -> list[AlignedPiece]:
    """The fixture, converted the way the import converts it (seconds to milliseconds)."""
    return [
        AlignedPiece(
            text=word["word"],
            start_ms=round(word["start_s"] * 1000),
            end_ms=round(word["end_s"] * 1000),
            success=word["success"],
        )
        for word in json.loads(_FIXTURE.read_text())["words"]
    ]


def _plan(*ids: UUID, instrumental: tuple[UUID, ...] = ()) -> PlanDocument:
    return PlanDocument(
        title="Harbour Lights",
        sections=tuple(
            PlanSection(id=id_, kind=StudioSectionKind.VERSE, instrumental=id_ in instrumental)
            for id_ in ids
        ),
    )


def _lyrics(*sections: tuple[UUID, tuple[str, ...]]) -> LyricsDocument:
    return LyricsDocument(
        language="en",
        sections=tuple(
            LyricsSection(section_id=id_, lines=tuple(LyricLine(text=text) for text in lines))
            for id_, lines in sections
        ),
    )


def _map(
    pieces: list[AlignedPiece] | None = None,
    *,
    verse: tuple[str, ...] = _VERSE_LINES,
    chorus: tuple[str, ...] = _CHORUS_LINES,
    duration_ms: int = _DURATION,
) -> AlignmentResult:
    return map_alignment(
        _fixture_pieces() if pieces is None else pieces,
        plan=_plan(_VERSE, _CHORUS),
        lyrics=_lyrics((_VERSE, verse), (_CHORUS, chorus)),
        duration_ms=duration_ms,
    )


def _lines(result: AlignmentResult) -> dict[tuple[UUID, int], tuple[int, int]]:
    return {
        (line.section_id, line.line_index): (line.start_ms, line.end_ms)
        for line in result.document.lines
    }


def _sections(result: AlignmentResult) -> list[tuple[UUID, int, int]]:
    return [(s.section_id, s.start_ms, s.end_ms) for s in result.document.sections]


def _words(result: AlignmentResult, section: UUID, index: int) -> list[tuple[str, int, int]]:
    (line,) = [
        line
        for line in result.document.lines
        if (line.section_id, line.line_index) == (section, index)
    ]
    return [(word.text, word.start_ms, word.end_ms) for word in line.words]


_ALL_TIMES = {
    (_VERSE, 0): (500, 2600),
    (_VERSE, 1): (3000, 5100),
    (_VERSE, 2): (6400, 9000),
    (_CHORUS, 0): (11_000, 13_000),
    (_CHORUS, 1): (14_000, 15_800),
}


# ---------------------------------------------------------------------------
# the spike's piece shapes
# ---------------------------------------------------------------------------


def test_with_the_exact_text_every_sung_line_is_timed() -> None:
    result = _map()

    assert _lines(result) == _ALL_TIMES
    assert (result.lines_timed, result.lines_untimed, result.words_dropped) == (5, 0, 0)
    assert _sections(result) == [(_VERSE, 500, 9000), (_CHORUS, 11_000, 15_800)]


def test_a_word_split_across_pieces_is_one_word_spanning_them() -> None:
    words = _words(_map(), _VERSE, 2)

    assert ("hull,", 7200, 7800) in words
    assert [text for text, _, _ in words] == [
        "I",
        "know",
        "each",
        "hull,",
        "one",
        "by",
        "one.",
    ]


def test_punctuation_riding_in_the_next_piece_never_stretches_the_word_before() -> None:
    result = _map()

    # ".\nI" is sung with "I" (6.40 s); "dark." ended at 5.10 s.
    assert _words(result, _VERSE, 1)[-1] == ("dark.", 4500, 5100)
    assert _words(result, _VERSE, 2)[0] == ("I", 6400, 6550)
    # ".\n\nCarry" likewise leaves "one." where it was sung.
    assert _words(result, _VERSE, 2)[-1] == ("one.", 8450, 9000)
    # ", one" starts the word "one" but does not lengthen "hull,".
    assert ("one", 7950, 8300) in _words(result, _VERSE, 2)


def test_a_word_with_a_piece_suno_could_not_place_is_inferred() -> None:
    result = _map()

    inferred = [word.text for line in result.document.lines for word in line.words if word.inferred]
    assert inferred == ["over"]


def test_section_headers_and_delivery_rows_are_never_timed() -> None:
    header = [
        AlignedPiece(text="[Verse]\n", start_ms=0, end_ms=100, success=True),
        AlignedPiece(text="[whispered]\n", start_ms=100, end_ms=200, success=True),
    ]

    result = _map(header + _fixture_pieces())

    assert _lines(result) == _ALL_TIMES
    assert not [w for line in result.document.lines for w in line.words if "[" in w.text]


# ---------------------------------------------------------------------------
# matching
# ---------------------------------------------------------------------------


def test_a_changed_word_still_times_the_line_and_only_the_matching_words() -> None:
    changed = (_VERSE_LINES[0], "I count the ships from the dark.", _VERSE_LINES[2])

    result = _map(verse=changed)

    assert _lines(result) == _ALL_TIMES
    assert [text for text, _, _ in _words(result, _VERSE, 1)] == [
        "I",
        "count",
        "the",
        "from",
        "the",
        "dark.",
    ]


def test_a_line_below_the_threshold_stays_untimed() -> None:
    rewritten = (_VERSE_LINES[0], "Nobody walks along this pier at all", _VERSE_LINES[2])

    result = _map(verse=rewritten)

    assert set(_lines(result)) == set(_ALL_TIMES) - {(_VERSE, 1)}
    assert (result.lines_timed, result.lines_untimed) == (4, 1)


@pytest.mark.parametrize(
    ("ours", "timed"),
    [
        ("one two three four five", True),  # all
        ("one two three x y", True),  # 0.6 exactly
        ("one two x y z", False),  # 0.4
    ],
)
def test_the_threshold_is_a_word_ratio_of_point_six(ours: str, timed: bool) -> None:
    assert LINE_MATCH_MIN_RATIO == 0.6
    pieces = [
        AlignedPiece(text=f" {word}", start_ms=n * 100, end_ms=n * 100 + 90, success=True)
        for n, word in enumerate(["one", "two", "three", "four", "five"])
    ]

    result = map_alignment(
        pieces,
        plan=_plan(_VERSE),
        lyrics=_lyrics((_VERSE, (ours,))),
        duration_ms=_DURATION,
    )

    assert (result.lines_timed == 1) is timed


def test_in_a_replaced_block_each_position_is_judged_on_its_own() -> None:
    """The locked decisions: lines pair position by position *when* their ratio is high enough,
    so one rewritten line does not untime the well-matched line after it."""
    rewritten = ("Something else entirely", "I count the ships from the dark.", _VERSE_LINES[2])

    result = _map(verse=rewritten)

    assert (_VERSE, 0) not in _lines(result)
    assert _lines(result)[(_VERSE, 1)] == _ALL_TIMES[(_VERSE, 1)]


def test_a_line_suno_did_not_sing_stays_untimed_and_its_neighbours_are_timed() -> None:
    extra = (_VERSE_LINES[0], "A line that was never recorded", *_VERSE_LINES[1:])

    result = _map(verse=extra)

    assert (_VERSE, 1) not in _lines(result)
    assert _lines(result)[(_VERSE, 0)] == _ALL_TIMES[(_VERSE, 0)]
    assert _lines(result)[(_VERSE, 2)] == _ALL_TIMES[(_VERSE, 1)]
    assert _lines(result)[(_VERSE, 3)] == _ALL_TIMES[(_VERSE, 2)]
    assert result.lines_untimed == 1


def test_text_that_differs_only_in_case_punctuation_and_composition_matches() -> None:
    pieces = [
        AlignedPiece(text="CAFÉ", start_ms=0, end_ms=500, success=True),
        AlignedPiece(text=" -- ÉTÉ!", start_ms=500, end_ms=900, success=True),
    ]

    result = map_alignment(
        pieces,
        plan=_plan(_VERSE),
        lyrics=_lyrics((_VERSE, ("café, été?",))),
        duration_ms=_DURATION,
    )

    assert _words(result, _VERSE, 0) == [("CAFÉ", 0, 500), ("ÉTÉ!", 500, 900)]


def _sung(lines: list[tuple[str, int]]) -> list[AlignedPiece]:
    """One piece per word, 100 ms each, every line starting at its own time."""
    pieces: list[AlignedPiece] = []
    for number, (text, start) in enumerate(lines):
        for index, word in enumerate(text.split()):
            prefix = ("\n" if number else "") if index == 0 else " "
            pieces.append(
                AlignedPiece(
                    text=f"{prefix}{word}",
                    start_ms=start + index * 100,
                    end_ms=start + index * 100 + 100,
                    success=True,
                )
            )
    return pieces


def test_a_repeated_chorus_times_each_occurrence_in_order() -> None:
    sung = [(line, at) for at, line in zip((1000, 2000), _CHORUS_LINES, strict=True)]
    sung += [("la la bridge", 3000)]
    sung += [(line, at) for at, line in zip((4000, 5000), _CHORUS_LINES, strict=True)]

    result = map_alignment(
        _sung(sung),
        plan=_plan(_CHORUS, _CHORUS_2),
        lyrics=_lyrics((_CHORUS, _CHORUS_LINES), (_CHORUS_2, _CHORUS_LINES)),
        duration_ms=_DURATION,
    )

    assert {key: start for key, (start, _) in _lines(result).items()} == {
        (_CHORUS, 0): 1000,
        (_CHORUS, 1): 2000,
        (_CHORUS_2, 0): 4000,
        (_CHORUS_2, 1): 5000,
    }


def test_an_instrumental_section_stays_untimed() -> None:
    result = map_alignment(
        _fixture_pieces(),
        plan=_plan(_VERSE, _BREAK, _CHORUS, instrumental=(_BREAK,)),
        lyrics=_lyrics((_VERSE, _VERSE_LINES), (_CHORUS, _CHORUS_LINES)),
        duration_ms=_DURATION,
    )

    assert [section for section, _, _ in _sections(result)] == [_VERSE, _CHORUS]
    assert result.lines_timed == 5


def test_lyrics_listed_in_another_order_map_the_same_in_plan_order() -> None:
    """S3-4a: the plan orders the lines; the lyrics document's own order plays no part."""
    reordered = map_alignment(
        _fixture_pieces(),
        plan=_plan(_VERSE, _CHORUS),
        lyrics=_lyrics((_CHORUS, _CHORUS_LINES), (_VERSE, _VERSE_LINES)),
        duration_ms=_DURATION,
    )

    assert reordered.document == _map().document


# ---------------------------------------------------------------------------
# no invented times
# ---------------------------------------------------------------------------


def _retimed(texts: tuple[str, ...], start_ms: int, end_ms: int) -> list[AlignedPiece]:
    return [
        AlignedPiece(text=p.text, start_ms=start_ms, end_ms=end_ms, success=p.success)
        if p.text in texts
        else p
        for p in _fixture_pieces()
    ]


def test_a_line_that_overlaps_the_one_before_is_dropped_never_shifted() -> None:
    # The chorus' first word now starts inside the last verse line.
    pieces = _retimed((".\n\nCarry",), 8000, 11_400)

    result = _map(pieces)

    assert set(_lines(result)) == set(_ALL_TIMES) - {(_CHORUS, 0)}
    assert all(_lines(result)[key] == _ALL_TIMES[key] for key in _lines(result))
    assert _sections(result) == [(_VERSE, 500, 9000), (_CHORUS, 14_000, 15_800)]
    assert result.words_dropped == 5


def test_a_word_that_overlaps_the_one_before_is_dropped_never_shifted() -> None:
    pieces = _retimed((" lights",), 900, 1450)  # starts before "harbour" (700-1100) ends

    result = _map(pieces)

    words = _words(result, _VERSE, 0)
    assert [text for text, _, _ in words] == ["The", "harbour", "are", "low", "tonight"]
    assert ("harbour", 700, 1100) in words
    assert result.words_dropped == 1
    assert _lines(result)[(_VERSE, 0)] == (500, 2600)


def test_a_span_past_the_end_of_the_audio_is_dropped() -> None:
    result = _map(duration_ms=15_000)

    assert set(_lines(result)) == set(_ALL_TIMES) - {(_CHORUS, 1)}
    assert _sections(result)[-1] == (_CHORUS, 11_000, 13_000)
    assert (result.lines_untimed, result.words_dropped) == (1, 3)


def test_a_negative_time_is_not_kept() -> None:
    result = _map(_retimed(("The",), -50, 700))

    assert _words(result, _VERSE, 0)[0][0] == "harbour"


def test_without_pieces_nothing_is_timed() -> None:
    result = _map([])

    assert (result.document.sections, result.document.lines) == ((), ())
    assert (result.lines_timed, result.lines_untimed, result.words_dropped) == (0, 5, 0)


def test_a_line_keeps_at_most_its_wire_number_of_words() -> None:
    text = " ".join(["go"] * 70)
    pieces = _sung([(text, 0)])

    result = map_alignment(
        pieces, plan=_plan(_VERSE), lyrics=_lyrics((_VERSE, (text,))), duration_ms=_DURATION
    )

    (line,) = result.document.lines
    assert len(line.words) == 64
    assert (line.end_ms, result.words_dropped) == (7000, 6)


def test_the_result_is_what_a_timeline_create_stores() -> None:
    document = _map().document

    assert normalize_timeline(document) == document
    assert msgspec.convert(timeline_content(document), type(document), strict=True) == document


def test_a_result_that_would_not_validate_raises_with_codes_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.studio.errors import DocumentIssue

    monkeypatch.setattr(
        suno_alignment,
        "validate_timeline",
        lambda *_args, **_kwargs: [
            DocumentIssue("lines[0]", "line_overlap"),
            DocumentIssue("lines[1]", "line_overlap"),
        ],
    )

    with pytest.raises(AlignmentMappingError) as caught:
        _map()

    assert caught.value.codes == ("line_overlap",)
    assert "harbour" not in str(caught.value)


def test_a_character_postgresql_cannot_store_is_a_mapping_error() -> None:
    pieces = [AlignedPiece(text="hom\x00e", start_ms=0, end_ms=100, success=True)]

    with pytest.raises(AlignmentMappingError) as caught:
        map_alignment(
            pieces,
            plan=_plan(_VERSE),
            lyrics=_lyrics((_VERSE, ("hom\x00e",))),
            duration_ms=_DURATION,
        )

    assert caught.value.codes == ("invalid_character",)


# ---------------------------------------------------------------------------
# the result is always a valid timeline
# ---------------------------------------------------------------------------

_VOCABULARY = ("sea", "tide", "home", "light", "one", "the", "I")
_LINE = st.lists(st.sampled_from(_VOCABULARY), min_size=1, max_size=5).map(" ".join)
_SECTION_LINES = st.lists(_LINE, min_size=1, max_size=4).map(tuple)
# Most spans follow the one before; some jump back (overlap), before zero or far ahead.
_JITTER = st.sampled_from([0] * 12 + [-1, -150, -2000, -10_000, 5000])


@st.composite
def _sung_lyrics(
    draw: st.DrawFn,
) -> tuple[list[tuple[str, ...]], list[AlignedPiece], int]:
    """Lyrics, an imperfect performance of them as pieces, and an audio duration.

    The performance drops, repeats, rewrites and reorders lines, splits words, hangs punctuation
    and line breaks on the next piece, and times some pieces badly.
    """
    sections: list[tuple[str, ...]] = draw(st.lists(_SECTION_LINES, min_size=1, max_size=4))
    sung: list[str] = []
    for line in (line for lines in sections for line in lines):
        fate = draw(st.sampled_from(["sing"] * 8 + ["skip", "twice", "rewrite", "extra"]))
        if fate == "skip":
            continue
        words = line.split()
        if fate == "rewrite":
            words[draw(st.integers(0, len(words) - 1))] = draw(st.sampled_from(_VOCABULARY))
        performed = " ".join(words)
        sung.append(performed)
        if fate == "twice":
            sung.append(performed)
        elif fate == "extra":
            sung.append(draw(_LINE))
    if len(sung) > 1 and draw(st.booleans()):
        first, second = draw(st.permutations(range(len(sung))))[:2]
        sung[first], sung[second] = sung[second], sung[first]

    pieces: list[AlignedPiece] = []
    clock = 0
    for number, line in enumerate(sung):
        for index, word in enumerate(line.split()):
            lead = draw(st.sampled_from(["\n", ".\n", ".\n\n"])) if index == 0 else " "
            if number == 0 and index == 0:
                lead = ""
            elif index and draw(st.integers(0, 5)) == 0:
                lead = ", "
            cut = draw(st.integers(1, len(word)))
            for part in (f"{lead}{word[:cut]}", word[cut:]):
                if not part:
                    continue
                begin = clock + draw(_JITTER)
                length = draw(st.integers(1, 200))
                pieces.append(
                    AlignedPiece(
                        text=part,
                        start_ms=begin,
                        end_ms=begin + length,
                        success=draw(st.integers(0, 9)) > 0,
                    )
                )
                clock += draw(st.integers(100, 260))
    duration_ms = draw(st.integers(min_value=max(1, clock // 2), max_value=clock + 500))
    return sections, pieces, duration_ms


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(case=_sung_lyrics(), reverse_lyrics=st.booleans())
def test_any_piece_stream_maps_to_a_valid_timeline(
    case: tuple[list[tuple[str, ...]], list[AlignedPiece], int], reverse_lyrics: bool
) -> None:
    sections, pieces, duration_ms = case
    ids = [UUID(int=100 + n) for n in range(len(sections))]
    plan = _plan(*ids)
    listed = list(zip(ids, sections, strict=True))
    lyrics = _lyrics(*(reversed(listed) if reverse_lyrics else listed))

    result = map_alignment(pieces, plan=plan, lyrics=lyrics, duration_ms=duration_ms)

    document = result.document
    assert validate_timeline(document, duration_ms=duration_ms, plan=plan, lyrics=lyrics) == []
    assert check_timeline_limits(document) == []
    total = sum(len(lines) for lines in sections)
    assert result.lines_timed == len(document.lines)
    assert result.lines_timed + result.lines_untimed == total
    # No invented times: every boundary is a boundary of some piece.
    starts = {piece.start_ms for piece in pieces}
    ends = {piece.end_ms for piece in pieces}
    for span in (*document.lines, *(w for line in document.lines for w in line.words)):
        assert span.start_ms in starts
        assert span.end_ms in ends
