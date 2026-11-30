"""Pure storyboard validation and director cut selection."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from msgspec.structs import replace

from src.core.audio_analysis import AudioAnalysis, AudioAnalysisSection, AudioBeat
from src.core.enums import StudioSectionKind
from src.studio.director.cuts import CUT_MENU_MAX, build_cut_menu, prepare_cut_menu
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
