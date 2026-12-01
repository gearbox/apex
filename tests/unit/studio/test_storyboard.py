"""Pure storyboard validation and director cut selection."""

from __future__ import annotations

from itertools import pairwise
from uuid import UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from msgspec.structs import replace

from src.core.audio_analysis import AudioAnalysis, AudioAnalysisSection, AudioBeat
from src.core.enums import StudioSectionKind
from src.studio.constraints import STORYBOARD_SHOT_MAX_MS, STORYBOARD_SHOT_MIN_MS
from src.studio.director.cuts import (
    CUT_FILL_GAP_MS,
    CUT_FILL_TARGET_MS,
    CUT_MENU_MAX,
    build_cut_menu,
    prepare_cut_menu,
)
from src.studio.documents import LyricsDocument, PlanDocument, PlanSection
from src.studio.storyboard import (
    Scene,
    Shot,
    ShotCast,
    StoryboardDocument,
    is_complete,
    normalize_storyboard,
    validate_storyboard,
    without_missing_cast,
)
from src.studio.timeline import LineSpan, SectionSpan, TimelineDocument


def _shot(start: int = 0, end: int = 1_000, **changes: object) -> Shot:
    return replace(Shot(id=uuid4(), start_ms=start, end_ms=end, description="A lake."), **changes)


def _scene(*shots: Shot, **changes: object) -> Scene:
    return replace(Scene(id=uuid4(), title="Shore", shots=shots), **changes)


def test_validation_collects_issues_across_scenes() -> None:
    member, missing, look = uuid4(), uuid4(), uuid4()
    first = _shot(2_000, 2_500)
    second = _shot(
        0,
        499,
        id=first.id,
        cast=(
            ShotCast(cast_member_id=member, look_id=look),
            ShotCast(cast_member_id=member),
            ShotCast(cast_member_id=missing),
        ),
    )
    document = StoryboardDocument(
        aspect_ratio="9:16",
        scenes=(_scene(first), _scene(second, _shot(2_500, 40_000), section_id=uuid4())),
    )
    issues = validate_storyboard(
        document, duration_ms=3_000, plan=PlanDocument(title="Song"), cast_lookup={member: set()}
    )
    assert {issue.code for issue in issues} == {
        "duplicate_id",
        "shot_out_of_range",
        "shot_too_short",
        "shot_too_long",
        "shot_order",
        "shot_overlap",
        "unknown_section",
        "cast_member_not_found",
        "cast_look_not_found",
        "duplicate_cast",
    }


def test_coverage_requires_exact_bounds_and_no_gaps() -> None:
    board = StoryboardDocument(aspect_ratio="16:9", scenes=(_scene(_shot(), _shot(1000, 2000)),))
    assert is_complete(board, duration_ms=2_000)
    assert not is_complete(board, duration_ms=2_001)
    assert not is_complete(replace(board, scenes=(_scene(_shot(1, 2000)),)), duration_ms=2_000)
    assert not is_complete(
        replace(board, scenes=(_scene(_shot(), _shot(1001, 2000)),)), duration_ms=2_000
    )


def test_every_text_limit_is_rechecked_after_nfc() -> None:
    expandable = "\u0958"
    board = normalize_storyboard(
        StoryboardDocument(
            aspect_ratio="1:1",
            style=expandable * 600,
            scenes=(
                _scene(
                    _shot(description=expandable * 1500, camera=expandable * 200),
                    title=expandable * 120,
                    setting=expandable * 600,
                ),
            ),
        )
    )
    issues = validate_storyboard(
        board, duration_ms=1_000, plan=PlanDocument(title="Song"), cast_lookup={}
    )
    assert [(issue.path, issue.code) for issue in issues] == [
        (path, "too_long_after_normalization")
        for path in (
            "style",
            "scenes[0].title",
            "scenes[0].setting",
            "scenes[0].shots[0].description",
            "scenes[0].shots[0].camera",
        )
    ]


def test_storyboard_count_and_byte_limits() -> None:
    shots = [_shot(i * 500, (i + 1) * 500, description="a" * 1500) for i in range(301)]
    board = StoryboardDocument(
        aspect_ratio="16:9",
        scenes=tuple(_scene(*shots[i : i + 40]) for i in range(0, len(shots), 40)),
    )
    issues = validate_storyboard(
        board, duration_ms=151_000, plan=PlanDocument(title="Song"), cast_lookup={}
    )
    assert {issue.code for issue in issues} == {"too_many_shots", "document_too_large"}


_ANA, _BEN, _COAT, _HAT = (UUID(int=n) for n in range(1, 5))
_LOOKUP = {_ANA: {_COAT}, _BEN: {_HAT}}


def _cast(*items: tuple[UUID, UUID | None]) -> tuple[ShotCast, ...]:
    return tuple(ShotCast(cast_member_id=member, look_id=look) for member, look in items)


def _board_with(*casts: tuple[ShotCast, ...]) -> StoryboardDocument:
    """One scene per two shots, one shot per cast, covering ``len(casts)`` seconds."""
    shots = [_shot(i * 1_000, (i + 1) * 1_000, cast=cast) for i, cast in enumerate(casts)]
    return StoryboardDocument(
        aspect_ratio="16:9",
        style="Grain",
        scenes=tuple(_scene(*shots[i : i + 2]) for i in range(0, len(shots), 2)),
    )


def _casts(board: StoryboardDocument) -> list[tuple[ShotCast, ...]]:
    return [shot.cast for scene in board.scenes for shot in scene.shots]


def _stripped_of_cast(board: StoryboardDocument) -> StoryboardDocument:
    return replace(
        board,
        scenes=tuple(
            replace(scene, shots=tuple(replace(shot, cast=()) for shot in scene.shots))
            for scene in board.scenes
        ),
    )


_GONE, _GONE_TOO, _OLD_LOOK, _OLDER_LOOK = (UUID(int=n) for n in range(11, 15))


@pytest.mark.parametrize(
    ("before", "after", "members_removed", "looks_cleared"),
    [
        pytest.param([()], [()], 0, 0, id="no-cast"),
        pytest.param(
            [_cast((_ANA, _COAT), (_BEN, None))],
            [_cast((_ANA, _COAT), (_BEN, None))],
            0,
            0,
            id="all-known",
        ),
        pytest.param([_cast((_GONE, None))], [()], 1, 0, id="shot-left-without-cast"),
        pytest.param(
            [_cast((_ANA, None), (_GONE, None), (_BEN, _HAT))],
            [_cast((_ANA, None), (_BEN, _HAT))],
            1,
            0,
            id="others-keep-their-order",
        ),
        pytest.param(
            [_cast((_GONE, None)), _cast((_GONE, None), (_ANA, None)), _cast((_GONE_TOO, None))],
            [(), _cast((_ANA, None)), ()],
            2,
            0,
            id="members-counted-once-each-across-scenes",
        ),
        pytest.param(
            [_cast((_ANA, _OLD_LOOK))], [_cast((_ANA, None))], 0, 1, id="look-gone-member-kept"
        ),
        pytest.param([_cast((_ANA, _HAT))], [_cast((_ANA, None))], 0, 1, id="another-members-look"),
        pytest.param(
            [_cast((_ANA, _OLD_LOOK)), _cast((_ANA, _OLD_LOOK)), _cast((_BEN, _OLDER_LOOK))],
            [_cast((_ANA, None)), _cast((_ANA, None)), _cast((_BEN, None))],
            0,
            2,
            id="looks-counted-once-each",
        ),
        pytest.param(
            [_cast((_GONE, _OLD_LOOK))], [()], 1, 0, id="a-removed-members-look-is-not-counted"
        ),
    ],
)
def test_missing_cast_is_taken_out_and_counted(
    before: list[tuple[ShotCast, ...]],
    after: list[tuple[ShotCast, ...]],
    members_removed: int,
    looks_cleared: int,
) -> None:
    board = _board_with(*before)
    result, members, looks = without_missing_cast(board, _LOOKUP)
    assert (_casts(result), members, looks) == (after, members_removed, looks_cleared)
    assert _stripped_of_cast(result) == _stripped_of_cast(board)
    assert without_missing_cast(result, _LOOKUP) == (result, 0, 0)


def test_a_clean_document_comes_back_unchanged_and_valid() -> None:
    board = _board_with(_cast((_ANA, _COAT)), _cast((_BEN, None)))
    result, members, looks = without_missing_cast(board, _LOOKUP)
    assert (result, members, looks) == (board, 0, 0)
    assert not validate_storyboard(
        result, duration_ms=2_000, plan=PlanDocument(title="Song"), cast_lookup=_LOOKUP
    )


def _analysis(*beats: AudioBeat, sections: tuple[AudioAnalysisSection, ...] = ()) -> AudioAnalysis:
    return AudioAnalysis(
        bpm=68.1,
        time_signature=4,
        key=None,
        beats=beats,
        sections=sections,
        dropped_beats=0,
        dropped_sections=0,
        partial=False,
    )


def test_cut_merge_preserves_sections_and_endpoints_and_uses_bar_one_only() -> None:
    section = PlanSection(id=uuid4(), kind=StudioSectionKind.VERSE, label="Shore")
    next_section = PlanSection(id=uuid4(), kind=StudioSectionKind.CHORUS)
    plan = PlanDocument(title="Song", sections=(section, next_section))
    timeline = TimelineDocument(
        sections=(
            SectionSpan(section_id=section.id, start_ms=500, end_ms=620),
            SectionSpan(section_id=next_section.id, start_ms=620, end_ms=1500),
        ),
        lines=(LineSpan(section_id=section.id, line_index=0, start_ms=505, end_ms=600),),
    )
    lyrics = LyricsDocument(language="en")
    analysis = _analysis(
        AudioBeat(t_ms=80, bar=1),
        AudioBeat(t_ms=430, bar=1),
        AudioBeat(t_ms=900, bar=5),
        AudioBeat(t_ms=1450, bar=1),
        sections=(AudioAnalysisSection(start_ms=940, end_ms=1300, label="Lift"),),
    )
    menu = prepare_cut_menu(timeline, plan, lyrics, analysis, 1500)
    assert [(cut.key, cut.t_ms, cut.reasons) for cut in menu.points] == [
        ("c0", 0, ("start", "downbeat")),
        ("c1", 500, ("downbeat", "section:Shore", "line")),
        ("c2", 620, ("section:chorus",)),
        ("c3", 940, ("analysis_section:Lift",)),
        ("c4", 1500, ("downbeat", "end")),
    ]
    assert menu.line_keys == {505: "c1"}
    assert build_cut_menu(timeline, plan, lyrics, analysis, 1500) == menu.points
    assert all(
        "downbeat" not in cut.reasons for cut in build_cut_menu(timeline, plan, lyrics, None, 1500)
    )


def test_thinning_drops_only_downbeat_only_cuts() -> None:
    plan = PlanDocument(title="Song")
    timeline = TimelineDocument(sections=())
    analysis = _analysis(
        *(AudioBeat(t_ms=200 * i, bar=1) for i in range(1, 1000)),
        sections=(AudioAnalysisSection(start_ms=50_000, end_ms=51_000, label="Break"),),
    )
    menu = prepare_cut_menu(timeline, plan, None, analysis, 200_000)
    assert 0 < len(menu.points) <= CUT_MENU_MAX
    assert menu.thinned == 1001 - len(menu.points)
    assert any(
        cut.t_ms == 50_000 and "analysis_section:Break" in cut.reasons for cut in menu.points
    )


def _coverable(points: tuple[int, ...], duration_ms: int) -> bool:
    """Whether dynamic programming can chain the first cut to the last with valid shot lengths."""
    reachable = {points[0]}
    for point in points[1:]:
        if any(
            STORYBOARD_SHOT_MIN_MS <= point - prior <= STORYBOARD_SHOT_MAX_MS for prior in reachable
        ):
            reachable.add(point)
    return duration_ms in reachable


def _section_plan(*ids: UUID) -> PlanDocument:
    return PlanDocument(
        title="Instrumental",
        sections=tuple(
            PlanSection(id=section_id, kind=StudioSectionKind.INSTRUMENTAL) for section_id in ids
        ),
    )


def test_fill_cuts_make_a_60_second_single_section_instrumental_coverable() -> None:
    section_id = uuid4()
    menu = prepare_cut_menu(
        TimelineDocument(sections=(SectionSpan(section_id=section_id, start_ms=0, end_ms=60_000),)),
        _section_plan(section_id),
        None,
        None,
        60_000,
    )
    assert [point.t_ms for point in menu.points] == list(range(0, 60_001, 4_000))
    assert all("fill" in point.reasons for point in menu.points[1:-1])
    assert _coverable(tuple(point.t_ms for point in menu.points), 60_000)


def test_fill_cuts_keep_a_45_second_section_start_exact() -> None:
    section_id = uuid4()
    menu = prepare_cut_menu(
        TimelineDocument(
            sections=(SectionSpan(section_id=section_id, start_ms=45_000, end_ms=180_000),)
        ),
        _section_plan(section_id),
        None,
        None,
        180_000,
    )
    times = [point.t_ms for point in menu.points]
    assert 45_000 in times
    assert next(point for point in menu.points if point.t_ms == 45_000).reasons == (
        "section:instrumental",
    )
    assert all(following - prior <= CUT_FILL_GAP_MS for prior, following in pairwise(times))
    assert any(point.t_ms < 45_000 and "fill" in point.reasons for point in menu.points)
    assert any(point.t_ms > 45_000 and "fill" in point.reasons for point in menu.points)
    assert _coverable(tuple(times), 180_000)


def test_fill_cuts_cover_a_40_second_instrumental_bridge_between_lyric_lines() -> None:
    section_id = uuid4()
    menu = prepare_cut_menu(
        TimelineDocument(
            sections=(SectionSpan(section_id=section_id, start_ms=0, end_ms=60_000),),
            lines=(
                LineSpan(section_id=section_id, line_index=0, start_ms=1_000, end_ms=2_000),
                LineSpan(section_id=section_id, line_index=1, start_ms=42_000, end_ms=44_000),
            ),
        ),
        _section_plan(section_id),
        LyricsDocument(language="en"),
        None,
        60_000,
    )
    times = [point.t_ms for point in menu.points]
    assert menu.line_keys[1_000] in {point.key for point in menu.points}
    assert menu.line_keys[42_000] in {point.key for point in menu.points}
    assert all(following - prior <= CUT_FILL_GAP_MS for prior, following in pairwise(times))
    assert _coverable(tuple(times), 60_000)


def test_fill_constants_are_shot_safe() -> None:
    assert CUT_FILL_TARGET_MS * 2 == CUT_FILL_GAP_MS
    assert CUT_FILL_GAP_MS <= STORYBOARD_SHOT_MAX_MS


def test_thinning_then_fill_covers_gaps_and_counts_only_thinned_points() -> None:
    section_id = uuid4()
    duration_ms = 600_000
    lines = tuple(
        LineSpan(
            section_id=section_id,
            line_index=index,
            start_ms=700 + index * 1_300,
            end_ms=1_000 + index * 1_300,
        )
        for index in range(348)
    )
    analysis = _analysis(*(AudioBeat(t_ms=4_000 * index, bar=1) for index in range(1, 150)))
    menu = prepare_cut_menu(
        TimelineDocument(
            sections=(SectionSpan(section_id=section_id, start_ms=0, end_ms=duration_ms),),
            lines=lines,
        ),
        _section_plan(section_id),
        LyricsDocument(language="en"),
        analysis,
        duration_ms,
    )
    times = [point.t_ms for point in menu.points]
    assert menu.thinned > 0
    assert any("fill" in point.reasons for point in menu.points)
    assert all(following - prior <= CUT_FILL_GAP_MS for prior, following in pairwise(times))
    assert menu.thinned == 149 - sum("downbeat" in point.reasons for point in menu.points)
    assert _coverable(tuple(times), duration_ms)


@given(
    duration_ms=st.integers(min_value=STORYBOARD_SHOT_MIN_MS, max_value=15 * 60_000),
    section_count=st.integers(min_value=1, max_value=64),
    gapped=st.booleans(),
    line_flags=st.lists(st.booleans(), min_size=64, max_size=64),
    analysis_enabled=st.booleans(),
    beat_offsets=st.lists(st.integers(min_value=0, max_value=9_999), max_size=16),
    analysis_offsets=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=9_999),
            st.integers(min_value=0, max_value=9_999),
        ),
        max_size=8,
    ),
)
def test_cut_menus_are_complete_for_generated_timelines(
    duration_ms: int,
    section_count: int,
    gapped: bool,
    line_flags: list[bool],
    analysis_enabled: bool,
    beat_offsets: list[int],
    analysis_offsets: list[tuple[int, int]],
) -> None:
    ids = tuple(UUID(int=index + 1) for index in range(section_count))
    plan = _section_plan(*ids)
    sections: list[SectionSpan] = []
    lines: list[LineSpan] = []
    bins = section_count * (2 if gapped else 1)
    for index, section_id in enumerate(ids):
        partition = index * (2 if gapped else 1)
        start = duration_ms * partition // bins
        end = duration_ms * (partition + 1) // bins
        if not gapped:
            end = duration_ms * (index + 1) // section_count
        sections.append(SectionSpan(section_id=section_id, start_ms=start, end_ms=end))
        if line_flags[index]:
            line_start = start + (end - start) // 3
            line_end = max(line_start + 1, start + (2 * (end - start)) // 3)
            lines.append(
                LineSpan(
                    section_id=section_id,
                    line_index=0,
                    start_ms=line_start,
                    end_ms=line_end,
                )
            )

    lyrics = LyricsDocument(language="en") if lines else None
    analysis = None
    if analysis_enabled:
        beats = tuple(
            AudioBeat(t_ms=offset * duration_ms // 10_000, bar=1 if index % 2 == 0 else 2)
            for index, offset in enumerate(sorted(set(beat_offsets)))
        )
        analysis_sections = tuple(
            AudioAnalysisSection(
                start_ms=start,
                end_ms=max(start + 1, end),
                label=f"A{index}",
            )
            for index, (start_offset, end_offset) in enumerate(analysis_offsets)
            if (start := start_offset * duration_ms // 10_000) < duration_ms
            for end in (end_offset * duration_ms // 10_000,)
        )
        analysis = _analysis(*beats, sections=analysis_sections)

    menu = prepare_cut_menu(
        TimelineDocument(sections=tuple(sections), lines=tuple(lines)),
        plan,
        lyrics,
        analysis,
        duration_ms,
    )
    times = tuple(point.t_ms for point in menu.points)
    assert all(following - prior <= CUT_FILL_GAP_MS for prior, following in pairwise(times))
    assert _coverable(times, duration_ms)
    assert {section.start_ms for section in sections} <= set(times)
    assert [point.key for point in menu.points] == [f"c{index}" for index in range(len(times))]
    assert all(prior < following for prior, following in pairwise(times))
    unfilled_size = sum("fill" not in point.reasons for point in menu.points)
    assert len(menu.points) <= unfilled_size + duration_ms // 2_667
