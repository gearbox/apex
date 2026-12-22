"""C1: ``assemble_musical`` follows the beat-assembly rules."""

from __future__ import annotations

import pytest

from src.audio_analysis.assembly import assemble_musical
from src.audio_analysis.types import NoBeatsFound, TrackedBeats

_HALF_SECOND = [index * 0.5 for index in range(1, 17)]  # 0.5 s … 8.0 s, 120 bpm


def _tracked(beats: list[float], downbeats: list[float]) -> TrackedBeats:
    return TrackedBeats(beats_s=tuple(beats), downbeats_s=tuple(downbeats))


def _bars(beats: list[float], downbeats: list[float], duration_ms: int = 10_000) -> list[int]:
    analysis = assemble_musical(_tracked(beats, downbeats), None, duration_ms)
    return [beat.bar for beat in analysis.beats]


def test_four_four() -> None:
    analysis = assemble_musical(_tracked(_HALF_SECOND, [0.5, 2.5, 4.5, 6.5]), "C major", 10_000)

    assert [beat.bar for beat in analysis.beats] == [1, 2, 3, 4] * 4
    assert analysis.time_signature == 4
    assert analysis.bpm == 120.0
    assert analysis.key == "C major"
    assert analysis.partial is False
    assert analysis.sections == ()
    assert analysis.dropped_beats == 0
    assert analysis.dropped_sections == 0
    assert analysis.beats[0].t_ms == 500


def test_beats_before_the_first_downbeat_are_unknown() -> None:
    # Two pickup beats, then downbeats every four beats.
    bars = _bars(_HALF_SECOND, [1.5, 3.5, 5.5])

    assert bars[:2] == [0, 0]
    assert bars[2:6] == [1, 2, 3, 4]
    assert bars[6:10] == [1, 2, 3, 4]


def test_no_downbeats_leaves_every_bar_unknown_and_marks_the_result_partial() -> None:
    analysis = assemble_musical(_tracked(_HALF_SECOND, []), None, 10_000)

    assert {beat.bar for beat in analysis.beats} == {0}
    assert analysis.time_signature is None
    assert analysis.partial is True
    assert analysis.bpm == 120.0


def test_three_four() -> None:
    beats = [index * 0.6 for index in range(1, 13)]
    downbeats = [0.6, 2.4, 4.2, 6.0]

    analysis = assemble_musical(_tracked(beats, downbeats), None, 10_000)

    assert [beat.bar for beat in analysis.beats] == [1, 2, 3] * 4
    assert analysis.time_signature == 3
    assert analysis.bpm == 100.0


def test_a_missed_downbeat_counts_on_instead_of_wrapping() -> None:
    # Downbeats at beats 0, 4 and 12: the one at 8 was missed.
    bars = _bars(_HALF_SECOND, [0.5, 2.5, 6.5])

    assert bars[:4] == [1, 2, 3, 4]
    assert bars[4:12] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert bars[12:] == [1, 2, 3, 4]


def test_the_meter_is_the_commonest_gap_and_a_tie_takes_the_smaller() -> None:
    # Gaps 4, 4, 8 -> 4; gaps 4, 8 -> a tie -> 4.
    assert (
        assemble_musical(_tracked(_HALF_SECOND, [0.5, 2.5, 4.5, 8.5]), None, 10_000).time_signature
        == 4
    )
    assert (
        assemble_musical(_tracked(_HALF_SECOND, [0.5, 2.5, 6.5]), None, 10_000).time_signature == 4
    )


def test_a_meter_outside_one_to_sixteen_is_not_reported() -> None:
    beats = [index * 0.5 for index in range(1, 41)]

    analysis = assemble_musical(_tracked(beats, [0.5, 9.0]), None, 30_000)  # 17 beats apart

    assert analysis.time_signature is None
    assert analysis.partial is False


def test_a_downbeat_far_from_every_beat_is_ignored() -> None:
    # 0.58 s is 80 ms from the beat at 0.5 s; 2.51 s is 10 ms from the beat at 2.5 s.
    analysis = assemble_musical(_tracked(_HALF_SECOND, [0.58, 2.51]), None, 10_000)

    bars = [beat.bar for beat in analysis.beats]
    assert bars[:4] == [0, 0, 0, 0]
    assert bars[4] == 1


def test_a_downbeat_exactly_at_the_limit_snaps() -> None:
    bars = _bars([1.0, 2.0, 3.0], [1.07])

    assert bars == [1, 2, 3]


def test_a_downbeat_snaps_to_the_nearer_beat() -> None:
    bars = _bars([1.0, 1.1, 1.2], [1.16])

    assert bars == [0, 0, 1]


def test_downbeats_on_one_beat_count_once() -> None:
    analysis = assemble_musical(_tracked(_HALF_SECOND, [0.5, 0.52, 2.5]), None, 10_000)

    assert analysis.time_signature == 4


def test_beats_out_of_range_and_not_increasing_are_dropped_and_counted() -> None:
    beats = [-0.2, 0.5, 0.5, 0.4, 1.0, float("nan"), 1.5, float("inf"), 20.0]

    analysis = assemble_musical(_tracked(beats, []), None, 5_000)

    assert [beat.t_ms for beat in analysis.beats] == [500, 1000, 1500]
    assert analysis.dropped_beats == 6


def test_a_beat_at_the_very_end_is_kept() -> None:
    analysis = assemble_musical(_tracked([1.0, 5.0], []), None, 5_000)

    assert [beat.t_ms for beat in analysis.beats] == [1000, 5000]


def test_beats_that_round_to_the_same_millisecond_keep_the_first() -> None:
    analysis = assemble_musical(_tracked([1.0001, 1.0002, 1.5], []), None, 5_000)

    assert [beat.t_ms for beat in analysis.beats] == [1000, 1500]
    assert analysis.dropped_beats == 1


def test_the_tempo_is_the_median_interval() -> None:
    # One long gap does not move the median: intervals 500, 500, 500, 2000.
    analysis = assemble_musical(_tracked([0.5, 1.0, 1.5, 2.0, 4.0], []), None, 10_000)

    assert analysis.bpm == 120.0


def test_the_tempo_is_rounded_to_two_places() -> None:
    analysis = assemble_musical(_tracked([0.0, 0.4, 0.8, 1.2], []), None, 5_000)

    assert analysis.bpm == 150.0
    analysis = assemble_musical(_tracked([0.0, 0.7, 1.4], []), None, 5_000)
    assert analysis.bpm == 85.71


def test_one_beat_has_no_tempo() -> None:
    analysis = assemble_musical(_tracked([1.0], [1.0]), None, 5_000)

    assert analysis.bpm is None
    assert analysis.time_signature is None
    assert [beat.bar for beat in analysis.beats] == [1]
    assert analysis.partial is False


def test_an_impossible_tempo_is_left_out() -> None:
    # 1 ms apart is 60,000 bpm: more than the column holds.
    analysis = assemble_musical(_tracked([1.0, 1.001, 1.002], []), None, 5_000)

    assert analysis.bpm is None
    assert len(analysis.beats) == 3


@pytest.mark.parametrize(
    "beats", [[], [-1.0, 99.0], [float("nan")]], ids=["empty", "all out of range", "not a number"]
)
def test_no_usable_beat_is_an_error(beats: list[float]) -> None:
    with pytest.raises(NoBeatsFound):
        assemble_musical(_tracked(beats, [0.5]), "C major", 5_000)


def test_the_key_is_passed_through_and_may_be_missing() -> None:
    assert assemble_musical(_tracked([1.0, 2.0], []), None, 5_000).key is None
    assert assemble_musical(_tracked([1.0, 2.0], []), "Bb major", 5_000).key == "Bb major"
