"""How a run's warnings are put together: ``join_warnings`` and ``lead_with``.

``lead_with``: the executor's ``pinned_memory_unavailable`` goes first and always survives.
"""

from __future__ import annotations

import pytest

from src.studio.planner.outcome import (
    MAX_WARNINGS,
    PINNED_MEMORY_UNAVAILABLE,
    REVISION_INCOMPLETE,
    WARNINGS_TRUNCATED,
    RunWarning,
    cap_warnings,
    join_warnings,
    lead_with,
)

pytestmark = pytest.mark.unit

LEAD = RunWarning(PINNED_MEMORY_UNAVAILABLE, count=2)


def _plain(count: int) -> list[RunWarning]:
    return [
        RunWarning("syllable_range_missed", path=f"sections[0].lines[{i}]") for i in range(count)
    ]


def test_the_warning_is_first_and_the_rest_keep_their_order() -> None:
    rest = _plain(3)
    assert lead_with(LEAD, rest) == [LEAD, *rest]
    assert lead_with(LEAD, []) == [LEAD]


def test_one_short_of_full_still_fits_without_dropping_anything() -> None:
    rest = _plain(MAX_WARNINGS - 1)
    result = lead_with(LEAD, rest)
    assert len(result) == MAX_WARNINGS
    assert result == [LEAD, *rest]


def test_a_full_list_gives_up_one_entry_but_keeps_the_lead_and_stays_within_the_cap() -> None:
    result = lead_with(LEAD, _plain(MAX_WARNINGS))
    assert len(result) == MAX_WARNINGS
    assert result[0] == LEAD
    assert result[-1].code == WARNINGS_TRUNCATED  # nothing marked the cut, so this does


def test_a_closing_marker_stays_last_in_a_full_list() -> None:
    for marker in (WARNINGS_TRUNCATED, REVISION_INCOMPLETE):
        full = [*_plain(MAX_WARNINGS - 1), RunWarning(marker)]
        result = lead_with(LEAD, full)
        assert len(result) == MAX_WARNINGS
        assert (result[0], result[-1]) == (LEAD, RunWarning(marker))


def test_a_list_cut_by_cap_warnings_keeps_revision_incomplete_through_lead_with() -> None:
    capped = cap_warnings([*_plain(150)])
    assert len(capped) == MAX_WARNINGS
    result = lead_with(LEAD, capped)
    assert len(result) == MAX_WARNINGS
    assert (result[0], result[-1].code) == (LEAD, WARNINGS_TRUNCATED)


def test_a_fact_counted_at_claim_and_again_at_save_is_one_warning_with_the_total() -> None:
    claimed = [
        RunWarning("cast_member_unavailable", count=2),
        RunWarning("cut_menu_thinned", count=7),
    ]
    saved = [
        RunWarning("parent_version_replaced"),
        RunWarning("cast_member_unavailable", count=3),
        RunWarning("cast_look_unavailable", count=1),
    ]
    assert join_warnings(claimed, saved) == [
        RunWarning("cast_member_unavailable", count=5),
        RunWarning("cut_menu_thinned", count=7),
        RunWarning("parent_version_replaced"),
        RunWarning("cast_look_unavailable", count=1),
    ]


def test_only_uncounted_or_placed_warnings_are_listed_side_by_side() -> None:
    placed = RunWarning("syllable_range_missed", path="sections[0].lines[0]", count=1)
    elsewhere = RunWarning("syllable_range_missed", path="sections[0].lines[1]", count=1)
    bare = RunWarning("revision_unchanged")
    assert join_warnings([placed, bare], [elsewhere, bare]) == [placed, bare, elsewhere, bare]


def test_joining_with_nothing_keeps_the_order() -> None:
    warnings = _plain(3)
    assert join_warnings(warnings, []) == warnings
    assert join_warnings([], warnings) == warnings
