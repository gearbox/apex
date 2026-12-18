"""The pure core of the final cut: frame plan, sizes, plan identity and readiness."""

from __future__ import annotations

from itertools import product
from typing import get_args
from uuid import UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from msgspec.structs import replace

from src.core.enums import StudioFinalCutShotReason, VideoResolution
from src.studio.constraints import STORYBOARD_SHOT_MAX_MS, STORYBOARD_SHOT_MIN_MS
from src.studio.final_cut import (
    FINAL_CUT_DIMENSIONS,
    FINAL_CUT_MAXRATE_BPS,
    CutShot,
    ShotProblem,
    default_resolution,
    estimated_max_bytes,
    frame_at,
    plan_from_json,
    plan_hash,
    plan_segments,
    plan_to_json,
    readiness,
)
from src.studio.storyboard import AspectRatio, Scene, Shot, StoryboardDocument
from src.studio.takes import TakeView, shot_fingerprint

pytestmark = pytest.mark.unit

_AUDIO = UUID(int=7)


def _shots(lengths: list[int]) -> list[CutShot]:
    shots: list[CutShot] = []
    start = 0
    for index, length in enumerate(lengths):
        shots.append(
            CutShot(
                shot_id=UUID(int=1000 + index),
                take_id=UUID(int=2000 + index),
                output_id=UUID(int=3000 + index),
                start_ms=start,
                end_ms=start + length,
            )
        )
        start += length
    return shots


_LENGTHS = st.lists(
    st.integers(min_value=STORYBOARD_SHOT_MIN_MS, max_value=STORYBOARD_SHOT_MAX_MS),
    min_size=1,
    max_size=120,
)


@given(_LENGTHS)
def test_plan_segments_sum_exactly_and_never_drift(lengths: list[int]) -> None:
    duration_ms = sum(lengths)
    segments = plan_segments(_shots(lengths), duration_ms)

    assert sum(segment.frames for segment in segments) == frame_at(duration_ms)
    assert min(segment.frames for segment in segments) >= 15
    # No drift: every boundary of the running total is the boundary's own frame.
    total = 0
    for segment in segments:
        total += segment.frames
        assert total == frame_at(segment.shot.end_ms)


def test_frame_at_rounds_half_up() -> None:
    assert [frame_at(t) for t in (0, 16, 17, 500, 1000, 60_000)] == [0, 0, 1, 15, 30, 1800]


@pytest.mark.parametrize(
    ("starts_ends", "duration_ms"),
    [
        ([], 1000),
        ([(0, 500), (600, 1000)], 1000),
        ([(0, 600), (500, 1000)], 1000),
        ([(100, 1000)], 1000),
        ([(0, 900)], 1000),
        ([(0, 1100)], 1000),
        ([(0, 0), (0, 1000)], 1000),
    ],
)
def test_plan_segments_refuses_a_broken_plan(
    starts_ends: list[tuple[int, int]], duration_ms: int
) -> None:
    shots = [
        CutShot(uuid4(), uuid4(), uuid4(), start_ms=start, end_ms=end) for start, end in starts_ends
    ]

    with pytest.raises(ValueError, match="final cut shots"):
        plan_segments(shots, duration_ms)


def test_default_resolution_is_the_lowest() -> None:
    assert default_resolution(["1080p", "720p"]) == VideoResolution.RES_720P
    assert default_resolution(["1080p"]) == VideoResolution.RES_1080P
    assert default_resolution(["720p", "480p", "1080p"]) == VideoResolution.RES_480P


def test_default_resolution_needs_a_known_value() -> None:
    with pytest.raises(ValueError, match=r"."):
        default_resolution([])
    with pytest.raises(ValueError, match="4k"):
        default_resolution(["4k"])


def test_dimensions_cover_every_aspect_and_resolution() -> None:
    aspects = get_args(AspectRatio.__value__)

    assert set(FINAL_CUT_DIMENSIONS) == set(product(aspects, VideoResolution))
    assert set(FINAL_CUT_MAXRATE_BPS) == set(VideoResolution)


@pytest.mark.parametrize("key", sorted(FINAL_CUT_DIMENSIONS), ids=str)
def test_every_dimension_is_even_and_has_the_aspect(key: tuple[str, VideoResolution]) -> None:
    aspect, _ = key
    width, height = FINAL_CUT_DIMENSIONS[key]  # type: ignore[index]
    wide, tall = (int(part) for part in aspect.split(":"))

    assert width % 2 == 0
    assert height % 2 == 0
    assert abs(width - height * wide / tall) <= 1


def test_estimated_max_bytes_rounds_up_and_a_full_length_1080p_cut_fits() -> None:
    assert estimated_max_bytes(1, VideoResolution.RES_480P) == 212  # 1692000 bit/s for 1 ms
    assert estimated_max_bytes(8_000, VideoResolution.RES_720P) == 3_192_000
    full = estimated_max_bytes(900_000, VideoResolution.RES_1080P)
    assert full == 584_100_000
    assert full <= 600 * 1024 * 1024


def test_the_plan_round_trips_through_its_stored_form() -> None:
    shots = _shots([1000, 2000])

    assert plan_from_json(plan_to_json(shots)) == tuple(shots)


def test_plan_hash_ignores_dict_order_and_covers_every_field() -> None:
    shots = _shots([1000, 2000])
    base = plan_hash(audio_upload_id=_AUDIO, width=1280, height=720, plan=shots)

    reordered = [dict(reversed(list(entry.items()))) for entry in plan_to_json(shots)]
    again = plan_hash(
        audio_upload_id=_AUDIO, width=1280, height=720, plan=plan_from_json(reordered)
    )
    assert again == base

    def changed(**fields: object) -> str:
        arguments: dict[str, object] = {
            "audio_upload_id": _AUDIO,
            "width": 1280,
            "height": 720,
            "plan": shots,
        }
        arguments.update(fields)
        return plan_hash(**arguments)  # type: ignore[arg-type]

    variants = [
        changed(audio_upload_id=UUID(int=8)),
        changed(width=1920),
        changed(height=1080),
        changed(plan=shots[:1]),
        changed(plan=list(reversed(shots))),
    ]
    for name, value in (
        ("shot_id", uuid4()),
        ("take_id", uuid4()),
        ("output_id", uuid4()),
        ("start_ms", 1),
        ("end_ms", 999),
    ):
        entry = plan_to_json(shots)[0]
        entry[name] = str(value) if isinstance(value, UUID) else value
        variants.append(changed(plan=[*plan_from_json([entry]), shots[1]]))

    assert base not in variants
    assert len(set(variants)) == len(variants)


def _storyboard(*lengths: int) -> StoryboardDocument:
    shots: list[Shot] = []
    start = 0
    for index, length in enumerate(lengths):
        shots.append(
            Shot(
                id=UUID(int=10 + index),
                start_ms=start,
                end_ms=start + length,
                description=f"Shot {index}.",
            )
        )
        start += length
    return StoryboardDocument(
        aspect_ratio="16:9",
        scenes=(Scene(id=UUID(int=1), title="Scene", shots=tuple(shots)),),
    )


def _view(document: StoryboardDocument, index: int, **changes: object) -> TakeView:
    scene = document.scenes[0]
    shot = scene.shots[index]
    facts: dict[str, object] = {
        "shot_id": shot.id,
        "fingerprint": shot_fingerprint(document, scene, shot),
        "duration_s": -(-(shot.end_ms - shot.start_ms) // 1000),
        "job_completed": True,
        "has_output": True,
        "expired": False,
    }
    facts.update(changes)
    return TakeView(**facts)  # type: ignore[arg-type]


def test_readiness_is_empty_when_every_pick_is_usable() -> None:
    document = _storyboard(2000, 3000)
    takes = {UUID(int=100 + i): _view(document, i) for i in range(2)}
    picks = {UUID(int=10 + i): UUID(int=100 + i) for i in range(2)}

    assert readiness(document, picks, takes) == ()


def test_readiness_names_each_shot_and_why() -> None:
    document = _storyboard(2000, 2000, 2000, 2000, 2000, 2000)
    takes = {
        UUID(int=101): _view(document, 1, fingerprint="edited"),
        UUID(int=102): _view(document, 2, duration_s=1),
        UUID(int=103): _view(document, 3, expired=True),
        UUID(int=104): _view(document, 4, has_output=False, job_completed=False),
    }
    picks = {UUID(int=10 + i): UUID(int=100 + i) for i in range(1, 6)}

    assert readiness(document, picks, takes) == (
        ShotProblem(UUID(int=10), StudioFinalCutShotReason.NO_PICK),
        ShotProblem(UUID(int=11), StudioFinalCutShotReason.PICK_OUT_OF_DATE),
        ShotProblem(UUID(int=12), StudioFinalCutShotReason.PICK_OUT_OF_DATE),
        ShotProblem(UUID(int=13), StudioFinalCutShotReason.TAKE_UNAVAILABLE),
        ShotProblem(UUID(int=14), StudioFinalCutShotReason.TAKE_UNAVAILABLE),
        ShotProblem(UUID(int=15), StudioFinalCutShotReason.TAKE_UNAVAILABLE),
    )


def test_readiness_is_per_storyboard_version() -> None:
    document = _storyboard(2000)
    takes = {UUID(int=100): _view(document, 0)}
    picks = {UUID(int=10): UUID(int=100)}
    edited = replace(document, style="Black and white")

    assert readiness(edited, picks, takes) == (
        ShotProblem(UUID(int=10), StudioFinalCutShotReason.PICK_OUT_OF_DATE),
    )
