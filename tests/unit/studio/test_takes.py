"""The pure core of shot takes: fingerprint, references, template, duration, usability (S4b)."""

# ruff: noqa: RUF001 - the template's range dash is an en dash on purpose

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from msgspec.structs import replace

from src.core.enums import VideoResolution
from src.core.library_ref import LibraryAssetSource
from src.studio.storyboard import Scene, Shot, ShotCast, StoryboardDocument
from src.studio.takes import (
    CastRenderInfo,
    TakeView,
    compose_shot_prompt,
    find_shot,
    image_markers,
    image_name,
    iter_shots,
    missing_image_markers,
    pick_references,
    plan_shot,
    resolution_covers,
    shot_fingerprint,
    take_duration_s,
    take_usable,
)

pytestmark = pytest.mark.unit

MEMBER = UUID("11111111-1111-4111-8111-111111111111")
LOOK = UUID("22222222-2222-4222-8222-222222222222")
PINNED_HASH = "b57eaf4c4bd29300a2f1d8292a8fb8251c506f376fa1b656a8b9290b65bac205"


def _shot(start: int = 0, end: int = 4_000, **changes: object) -> Shot:
    base = Shot(
        id=uuid4(),
        start_ms=start,
        end_ms=end,
        description="Mira walks along the shore.",
        camera="Slow push-in",
        cast=(ShotCast(cast_member_id=MEMBER, look_id=LOOK),),
    )
    return replace(base, **changes)


def _board(shot: Shot, **scene_changes: object) -> tuple[StoryboardDocument, Scene, Shot]:
    scene = replace(
        Scene(id=uuid4(), title="Shore", setting="A grey beach at dawn.", shots=(shot,)),
        **scene_changes,
    )
    board = StoryboardDocument(aspect_ratio="16:9", style="Soft 35mm film", scenes=(scene,))
    return board, scene, shot


def _info(
    name: str,
    refs: int,
    *,
    appearance: str | None = None,
    asset_ids: tuple[UUID, ...] | None = None,
) -> CastRenderInfo:
    ids = tuple(uuid4() for _ in range(refs))
    assets = asset_ids or tuple(uuid4() for _ in range(refs))
    assert len(assets) == refs
    return CastRenderInfo(
        name=name,
        appearance=appearance,
        reference_ids=ids,
        look_reference_ids={},
        reference_assets={
            ref_id: (LibraryAssetSource.UPLOAD, asset_id)
            for ref_id, asset_id in zip(ids, assets, strict=True)
        },
    )


# -- the fingerprint --------------------------------------------------------------------------


def test_the_fingerprint_is_pinned_to_a_known_hash() -> None:
    board, scene, shot = _board(_shot())
    assert shot_fingerprint(board, scene, shot) == PINNED_HASH


def test_the_fingerprint_is_stable_and_shaped_like_a_sha256() -> None:
    board, scene, shot = _board(_shot())
    first = shot_fingerprint(board, scene, shot)
    second = shot_fingerprint(board, scene, shot)
    assert first == second
    assert len(first) == 64
    assert int(first, 16) >= 0


def _fingerprint_after(**shot_changes: object) -> str:
    board, scene, shot = _board(replace(_shot(), id=UUID(int=1), **shot_changes))
    return shot_fingerprint(board, scene, shot)


def test_the_description_is_part_of_the_fingerprint() -> None:
    assert _fingerprint_after() != _fingerprint_after(description="Mira runs.")


def test_the_camera_is_part_of_the_fingerprint() -> None:
    assert _fingerprint_after() != _fingerprint_after(camera="Handheld")
    assert _fingerprint_after() != _fingerprint_after(camera=None)


def test_the_cast_members_are_part_of_the_fingerprint() -> None:
    other = (ShotCast(cast_member_id=uuid4(), look_id=LOOK),)
    assert _fingerprint_after() != _fingerprint_after(cast=other)


def test_the_look_is_part_of_the_fingerprint() -> None:
    assert _fingerprint_after() != _fingerprint_after(
        cast=(ShotCast(cast_member_id=MEMBER, look_id=None),)
    )


def test_the_cast_order_is_part_of_the_fingerprint() -> None:
    second = uuid4()
    forward = (ShotCast(cast_member_id=MEMBER), ShotCast(cast_member_id=second))
    backward = (ShotCast(cast_member_id=second), ShotCast(cast_member_id=MEMBER))
    assert _fingerprint_after(cast=forward) != _fingerprint_after(cast=backward)


def test_the_scene_setting_is_part_of_the_fingerprint() -> None:
    shot = _shot()
    board, scene, _ = _board(shot)
    other_board, other_scene, _ = _board(shot, setting="A quarry.")
    assert shot_fingerprint(board, scene, shot) != shot_fingerprint(other_board, other_scene, shot)


def test_the_storyboard_style_is_part_of_the_fingerprint() -> None:
    shot = _shot()
    board, scene, _ = _board(shot)
    restyled = replace(board, style="Neon noir")
    assert shot_fingerprint(board, scene, shot) != shot_fingerprint(restyled, scene, shot)


def test_the_aspect_ratio_is_part_of_the_fingerprint() -> None:
    shot = _shot()
    board, scene, _ = _board(shot)
    portrait = replace(board, aspect_ratio="9:16")
    assert shot_fingerprint(board, scene, shot) != shot_fingerprint(portrait, scene, shot)


def test_the_shot_times_are_not_part_of_the_fingerprint() -> None:
    """A retimed shot keeps its takes; their clip length is checked separately."""
    assert _fingerprint_after() == _fingerprint_after(start_ms=1_000, end_ms=9_000)


def test_the_scene_title_and_ids_are_not_part_of_the_fingerprint() -> None:
    shot = _shot()
    board, scene, _ = _board(shot)
    renamed = replace(scene, title="Another title", id=uuid4(), section_id=uuid4())
    assert shot_fingerprint(board, scene, shot) == shot_fingerprint(board, renamed, shot)


def test_a_reference_image_change_does_not_move_the_fingerprint() -> None:
    """The fingerprint reads the storyboard only: the cast's images are not in it (S4b-7)."""
    shot = _shot()
    board, scene, _ = _board(shot)
    before = shot_fingerprint(board, scene, shot)
    cast = {MEMBER: _info("Mira", 3)}
    pick_references(shot, cast)  # reading the cast changes nothing about the document
    assert shot_fingerprint(board, scene, shot) == before


# -- reference selection ----------------------------------------------------------------------


def _shot_with_members(count: int) -> tuple[Shot, list[UUID]]:
    members = [uuid4() for _ in range(count)]
    return _shot(cast=tuple(ShotCast(cast_member_id=m) for m in members)), members


@pytest.mark.parametrize(
    ("members", "expected"),
    [(1, [8]), (2, [4, 4]), (3, [3, 3, 2])],
)
def test_eight_slots_are_shared_fairly_with_the_remainder_to_the_earliest(
    members: int, expected: list[int]
) -> None:
    shot, ids = _shot_with_members(members)
    cast = {m: _info(f"M{i}", 10) for i, m in enumerate(ids)}
    plans = pick_references(shot, cast)
    assert [len(plan.reference_ids) for plan in plans] == expected
    assert sum(len(plan.reference_ids) for plan in plans) == 8


def test_four_members_with_references_get_two_each() -> None:
    """The model accepts four members here; the storyboard cap of three never reaches it."""
    shot, ids = _shot_with_members(4)
    cast = {m: _info(f"M{i}", 5) for i, m in enumerate(ids)}
    plans = pick_references(shot, cast)
    assert [len(plan.reference_ids) for plan in plans] == [2, 2, 2, 2]


def test_a_member_with_fewer_references_than_their_share_leaves_slots_unused() -> None:
    shot, ids = _shot_with_members(2)
    cast = {ids[0]: _info("A", 1), ids[1]: _info("B", 9)}
    plans = pick_references(shot, cast)
    assert [len(plan.reference_ids) for plan in plans] == [1, 4]


def test_a_member_without_references_does_not_take_a_slot() -> None:
    shot, ids = _shot_with_members(3)
    cast = {ids[0]: _info("A", 0), ids[1]: _info("B", 9), ids[2]: _info("C", 9)}
    plans = pick_references(shot, cast)
    assert [len(plan.reference_ids) for plan in plans] == [0, 4, 4]
    assert plans[0].images == ()


def test_references_keep_their_stored_order_and_images_are_numbered_across_members() -> None:
    shot, ids = _shot_with_members(2)
    cast = {ids[0]: _info("A", 3), ids[1]: _info("B", 2)}
    plans = pick_references(shot, cast)
    assert plans[0].reference_ids == cast[ids[0]].reference_ids[:3]
    assert plans[0].images == (1, 2, 3)
    assert plans[1].images == (4, 5)


def test_two_references_to_one_asset_in_a_member_are_one_image() -> None:
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    shared = uuid4()
    info = _info("Mira", 2, asset_ids=(shared, shared))
    plan = pick_references(shot, {MEMBER: info})[0]

    assert plan.images == (1,)
    assert len(plan.reference_ids) == 1
    assert plan.reference_ids == (info.reference_ids[0],)
    board, scene, _ = _board(shot)
    assert compose_shot_prompt(board, scene, shot, (plan,)).splitlines()[-1] == "Image 1 is Mira"


def test_shared_assets_across_members_reuse_image_numbers() -> None:
    shot, ids = _shot_with_members(2)
    asset_a, asset_b = uuid4(), uuid4()
    mira = _info("Mira", 1, asset_ids=(asset_a,))
    lena = _info("Lena", 2, asset_ids=(asset_a, asset_b))
    plans = pick_references(shot, {ids[0]: mira, ids[1]: lena})
    board, scene, _ = _board(shot)
    prompt = compose_shot_prompt(board, scene, shot, plans)

    assert plans[0].images == (1,)
    assert plans[1].images == (1, 2)
    assert tuple(ref for plan in plans for ref in plan.reference_ids) == (
        mira.reference_ids[0],
        lena.reference_ids[1],
    )
    assert "Image 1 is Mira" in prompt
    assert "Image 1–2 are Lena" in prompt


def test_non_contiguous_shared_images_are_named_as_separate_markers() -> None:
    shot, ids = _shot_with_members(3)
    a, b, c, d = (uuid4() for _ in range(4))
    cast = {
        ids[0]: _info("Mira", 2, asset_ids=(a, b)),
        ids[1]: _info("Lena", 1, asset_ids=(c,)),
        ids[2]: _info("Kai", 2, asset_ids=(a, d)),
    }
    plans = pick_references(shot, cast)
    board, scene, _ = _board(shot)
    prompt = compose_shot_prompt(board, scene, shot, plans)

    assert plans[2].images == (1, 4)
    assert image_name(plans[2]) == "Image 1 and Image 4"
    assert "Image 1 and Image 4 are Kai" in prompt
    assert image_markers(prompt) == {"Image 1-2", "Image 3", "Image 1", "Image 4"}


def test_duplicate_images_are_free_and_new_images_remain_within_the_share() -> None:
    shot, ids = _shot_with_members(2)
    shared = tuple(uuid4() for _ in range(4))
    new = tuple(uuid4() for _ in range(4))
    cast = {
        ids[0]: _info("Mira", 8, asset_ids=(*shared, *(uuid4() for _ in range(4)))),
        ids[1]: _info("Lena", 8, asset_ids=(*shared, *new)),
    }
    plans = pick_references(shot, cast)

    assert plans[0].images == (1, 2, 3, 4)
    assert plans[1].images == tuple(range(1, 9))
    assert len(tuple(ref for plan in plans for ref in plan.reference_ids)) == 8


@settings(max_examples=100, suppress_health_check=[HealthCheck.too_slow])
@given(
    member_assets=st.lists(
        st.lists(st.integers(min_value=0, max_value=12), min_size=0, max_size=10),
        min_size=0,
        max_size=3,
    )
)
def test_shared_asset_plans_preserve_numbering_invariants(
    member_assets: list[list[int]],
) -> None:
    shot, member_ids = _shot_with_members(len(member_assets))
    distinct_assets = {label: uuid4() for refs in member_assets for label in refs}
    cast = {
        member_id: _info(
            f"M{index}", len(labels), asset_ids=tuple(distinct_assets[label] for label in labels)
        )
        for index, (member_id, labels) in enumerate(zip(member_ids, member_assets, strict=True))
    }
    plans = pick_references(shot, cast)
    introduced = tuple(ref for plan in plans for ref in plan.reference_ids)
    member_by_reference = {
        reference_id: plan.member_id for plan in plans for reference_id in plan.reference_ids
    }
    introduced_assets = [
        cast[member_by_reference[reference_id]].reference_assets[reference_id]
        for reference_id in introduced
    ]

    assert len(introduced) <= 8
    assert len(introduced_assets) == len(set(introduced_assets))
    image_assets = dict(zip(range(1, len(introduced_assets) + 1), introduced_assets, strict=True))
    for plan in plans:
        assert all(1 <= image <= len(introduced) for image in plan.images)
        member_asset_keys = set(cast[plan.member_id].reference_assets.values())
        assert all(image_assets[image] in member_asset_keys for image in plan.images)

    # With no shared assets, allocation is exactly the old fair contiguous prefix per member.
    if len({label for refs in member_assets for label in refs}) == sum(map(len, member_assets)):
        active = sum(bool(labels) for labels in member_assets)
        shares = (
            [
                8 // active + (index < 8 % active)
                for index, labels in enumerate(member_assets)
                if labels
            ]
            if active
            else []
        )
        rank = 0
        next_image = 1
        for labels, plan in zip(member_assets, plans, strict=True):
            expected_count = min(len(labels), shares[rank]) if labels else 0
            if labels:
                rank += 1
            assert plan.images == tuple(range(next_image, next_image + expected_count))
            assert plan.reference_ids == cast[plan.member_id].reference_ids[:expected_count]
            next_image += expected_count


def test_a_look_selects_only_its_own_references() -> None:
    info = _info("Mira", 5)
    chosen = (info.reference_ids[3], info.reference_ids[1])
    info = replace_info(info, look_reference_ids={LOOK: chosen})
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER, look_id=LOOK),))
    plans = pick_references(shot, {MEMBER: info})
    assert plans[0].reference_ids == chosen


def test_without_a_look_all_of_the_members_references_are_used() -> None:
    info = _info("Mira", 4)
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    assert pick_references(shot, {MEMBER: info})[0].reference_ids == info.reference_ids


def test_a_look_without_references_contributes_none() -> None:
    info = replace_info(_info("Mira", 4), look_reference_ids={LOOK: ()})
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER, look_id=LOOK),))
    assert pick_references(shot, {MEMBER: info})[0].reference_ids == ()


def test_a_shot_without_cast_has_no_references() -> None:
    assert pick_references(_shot(cast=()), {}) == ()


def replace_info(info: CastRenderInfo, **changes: object) -> CastRenderInfo:
    return CastRenderInfo(
        name=str(changes.get("name", info.name)),
        appearance=info.appearance,
        reference_ids=info.reference_ids,
        look_reference_ids=changes.get("look_reference_ids", info.look_reference_ids),  # type: ignore[arg-type]
        reference_assets=info.reference_assets,
    )


# -- mode and the plan --------------------------------------------------------------------------


def test_a_shot_with_references_is_r2v_and_one_without_is_t2v() -> None:
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    board, scene, _ = _board(shot)
    with_refs = plan_shot(board, scene, shot, {MEMBER: _info("Mira", 2)}, model_min=2, model_max=30)
    without = plan_shot(board, scene, shot, {MEMBER: _info("Mira", 0)}, model_min=2, model_max=30)
    assert with_refs.mode == "r2v"
    assert len(with_refs.reference_ids) == 2
    assert without.mode == "t2v"
    assert without.reference_ids == ()


def test_a_landscape_shot_without_cast_is_t2v() -> None:
    shot = _shot(cast=())
    board, scene, _ = _board(shot)
    plan = plan_shot(board, scene, shot, {}, model_min=2, model_max=30)
    assert plan.mode == "t2v"
    assert plan.prompt.startswith("Style: Soft 35mm film")


# -- the prompt template ----------------------------------------------------------------------


def test_the_template_has_its_parts_in_order() -> None:
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    board, scene, _ = _board(shot)
    info = _info("Mira", 3, appearance="Tall, red coat.")
    prompt = compose_shot_prompt(board, scene, shot, pick_references(shot, {MEMBER: info}))
    assert prompt.splitlines() == [
        "Style: Soft 35mm film",
        "Setting: A grey beach at dawn.",
        "Mira walks along the shore.",
        "Camera: Slow push-in",
        "Image 1–3 are Mira: Tall, red coat.",
    ]


def test_a_single_reference_reads_as_is() -> None:
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    board, scene, _ = _board(shot)
    prompt = compose_shot_prompt(
        board, scene, shot, pick_references(shot, {MEMBER: _info("Mira", 1)})
    )
    assert prompt.splitlines()[-1] == "Image 1 is Mira"


def test_two_members_name_their_images_by_range() -> None:
    shot, ids = _shot_with_members(2)
    board, scene, _ = _board(shot)
    cast = {ids[0]: _info("Mira", 5, appearance="Tall."), ids[1]: _info("Jo", 5)}
    prompt = compose_shot_prompt(board, scene, shot, pick_references(shot, cast))
    assert "Image 1–4 are Mira: Tall." in prompt
    assert "Image 5–8 are Jo" in prompt


def test_a_member_without_references_is_described_by_text_only() -> None:
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    board, scene, _ = _board(shot)
    info = _info("Mira", 0, appearance="Tall, red coat.")
    prompt = compose_shot_prompt(board, scene, shot, pick_references(shot, {MEMBER: info}))
    assert prompt.splitlines()[-1] == "Mira: Tall, red coat."


def test_a_member_with_nothing_to_say_adds_no_line() -> None:
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    board, scene, _ = _board(shot)
    prompt = compose_shot_prompt(
        board, scene, shot, pick_references(shot, {MEMBER: _info("Mira", 0)})
    )
    assert "Mira" not in prompt.replace("Mira walks along the shore.", "")


def test_empty_parts_are_omitted() -> None:
    shot = replace(_shot(cast=()), camera=None)
    scene = Scene(id=uuid4(), title="Shore", setting=None, shots=(shot,))
    board = StoryboardDocument(aspect_ratio="16:9", style=None, scenes=(scene,))
    assert compose_shot_prompt(board, scene, shot, ()) == "Mira walks along the shore."


def test_the_template_is_deterministic() -> None:
    shot = _shot(cast=(ShotCast(cast_member_id=MEMBER),))
    board, scene, _ = _board(shot)
    refs = pick_references(shot, {MEMBER: _info("Mira", 2)})
    first = compose_shot_prompt(board, scene, shot, refs)
    second = compose_shot_prompt(board, scene, shot, refs)
    assert first == second


def test_the_template_is_nfc_normalized() -> None:
    shot = replace(_shot(cast=()), description="Café")
    board, scene, _ = _board(shot)
    assert compose_shot_prompt(board, scene, shot, ()).endswith("Café\nCamera: Slow push-in")


@given(description=st.text().map(lambda text: f"x{text}"))
def test_a_nonempty_description_never_makes_an_empty_template(description: str) -> None:
    shot = replace(_shot(cast=()), description=description)
    board, scene, _ = _board(shot)
    assert compose_shot_prompt(board, scene, shot, ())


# -- duration -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("length_ms", "expected"),
    [(500, 2), (1_999, 2), (2_000, 2), (2_001, 3), (4_000, 4), (4_001, 5), (30_000, 30)],
)
def test_the_duration_rounds_up_and_clamps_to_the_models_minimum(
    length_ms: int, expected: int
) -> None:
    shot = _shot(0, length_ms)
    assert take_duration_s(shot, model_min=2, model_max=30) == expected


def test_the_duration_clamps_to_the_models_maximum() -> None:
    assert take_duration_s(_shot(0, 45_000), model_min=2, model_max=30) == 30


# -- usability ----------------------------------------------------------------------------------


def _view(shot: Shot, fingerprint: str, **changes: object) -> TakeView:
    return replace_view(
        TakeView(
            shot_id=shot.id,
            fingerprint=fingerprint,
            duration_s=4,
            job_completed=True,
            has_output=True,
            expired=False,
        ),
        **changes,
    )


def replace_view(view: TakeView, **changes: object) -> TakeView:
    fields = {
        "shot_id": view.shot_id,
        "fingerprint": view.fingerprint,
        "duration_s": view.duration_s,
        "job_completed": view.job_completed,
        "has_output": view.has_output,
        "expired": view.expired,
    }
    fields.update(changes)
    return TakeView(**fields)  # type: ignore[arg-type]


def test_a_matching_completed_long_enough_take_is_usable() -> None:
    shot = _shot(0, 4_000)
    assert take_usable(_view(shot, "fp"), shot, "fp")


def test_a_take_of_another_shot_is_not_usable() -> None:
    shot = _shot(0, 4_000)
    assert not take_usable(_view(shot, "fp", shot_id=uuid4()), shot, "fp")


def test_a_take_with_another_fingerprint_is_not_usable() -> None:
    shot = _shot(0, 4_000)
    assert not take_usable(_view(shot, "old"), shot, "new")


def test_a_take_whose_job_has_not_completed_is_not_usable() -> None:
    shot = _shot(0, 4_000)
    assert not take_usable(_view(shot, "fp", job_completed=False), shot, "fp")


def test_a_take_without_an_output_is_not_usable() -> None:
    shot = _shot(0, 4_000)
    assert not take_usable(_view(shot, "fp", has_output=False), shot, "fp")


def test_an_expired_take_is_not_usable() -> None:
    shot = _shot(0, 4_000)
    assert not take_usable(_view(shot, "fp", expired=True), shot, "fp")


def test_a_clip_shorter_than_the_shot_is_not_usable_and_an_equal_one_is() -> None:
    longer = _shot(0, 4_001)
    exact = _shot(0, 4_000)
    assert not take_usable(_view(longer, "fp"), longer, "fp")
    assert take_usable(_view(exact, "fp"), exact, "fp")


def test_a_retimed_shot_that_got_shorter_keeps_its_take() -> None:
    shot = _shot(1_000, 3_000)
    assert take_usable(_view(shot, "fp"), shot, "fp")


def test_the_resolution_rank_covers_the_enum() -> None:
    from src.studio.takes import _RESOLUTION_RANK

    assert set(_RESOLUTION_RANK) == set(VideoResolution)


@pytest.mark.parametrize(
    ("have", "want", "covers"),
    [
        (VideoResolution.RES_480P, VideoResolution.RES_480P, True),
        (VideoResolution.RES_480P, VideoResolution.RES_720P, False),
        (VideoResolution.RES_480P, VideoResolution.RES_1080P, False),
        (VideoResolution.RES_720P, VideoResolution.RES_480P, True),
        (VideoResolution.RES_720P, VideoResolution.RES_720P, True),
        (VideoResolution.RES_720P, VideoResolution.RES_1080P, False),
        (VideoResolution.RES_1080P, VideoResolution.RES_480P, True),
        (VideoResolution.RES_1080P, VideoResolution.RES_720P, True),
        (VideoResolution.RES_1080P, VideoResolution.RES_1080P, True),
    ],
)
def test_resolution_covers_full_grid(
    have: VideoResolution, want: VideoResolution, covers: bool
) -> None:
    assert resolution_covers(have.value, want) is covers


def test_resolution_covers_rejects_unknown_stored_values() -> None:
    with pytest.raises(ValueError):
        resolution_covers("4k", VideoResolution.RES_1080P)


# -- navigation ----------------------------------------------------------------------------------


def test_shots_are_found_and_walked_in_document_order() -> None:
    first, second = _shot(0, 1_000), _shot(1_000, 2_000)
    scene = Scene(id=uuid4(), title="Shore", shots=(first, second))
    board = StoryboardDocument(aspect_ratio="16:9", scenes=(scene,))
    assert [shot.id for _, shot in iter_shots(board)] == [first.id, second.id]
    found = find_shot(board, second.id)
    assert found is not None
    assert found[1] is second
    assert find_shot(board, uuid4()) is None


# -- the "Image N" markers the AI rewrite must keep -----------------------------------------------


def test_markers_read_numbers_and_ranges_in_one_spelling() -> None:
    text = "Image 1–3 are Mira; image 4 is Jo; Image 5 - 6 are Lee."
    assert image_markers(text) == {"Image 1-3", "Image 4", "Image 5-6"}


def test_a_rewrite_that_keeps_every_marker_misses_none() -> None:
    source = "Image 1–3 are Mira, Image 4 is Jo."
    rewritten = "A wide shot of Image 1-3 (Mira) beside Image 4 (Jo)."
    assert missing_image_markers(source, rewritten) == frozenset()


def test_a_dropped_marker_is_reported() -> None:
    source = "Image 1–3 are Mira, Image 4 is Jo."
    assert missing_image_markers(source, "Mira walks.") == {"Image 1-3", "Image 4"}


def test_a_rewrite_that_drops_a_non_contiguous_marker_is_reported() -> None:
    source = "Image 1 and Image 4 are Kai"
    assert missing_image_markers(source, "Image 1 is Kai") == {"Image 4"}


def test_a_renumbered_marker_counts_as_missing() -> None:
    assert missing_image_markers("Image 2 is Jo.", "Image 3 is Jo.") == {"Image 2"}


def test_a_source_without_markers_requires_none() -> None:
    assert missing_image_markers("Mira walks.", "Anything at all.") == frozenset()
