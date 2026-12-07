"""Quoting and queueing takes (S4b-3, S4b-5, S4b-14, S4b-15): the request side only queues."""

# ruff: noqa: RUF001 - the template's range dash is an en dash on purpose

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text, update

from src.api.schemas.studio import CastReferencePatch
from src.api.schemas.studio_storyboards import StoryboardCreate
from src.api.schemas.studio_takes import TakeCreate
from src.api.services.billing import BillingService
from src.api.services.billing_errors import InsufficientBalanceError
from src.api.services.generation.service import GenerationService
from src.api.services.pricing import PricingService
from src.core.enums import StudioStoryboardOrigin, VideoResolution
from src.core.library_ref import LibraryAssetSource, format_asset_ref
from src.core.uid import new_id
from src.db.models.billing import PricingRule, TokenTransaction
from src.db.models.studio import StudioShotTake, StudioTakeRequest
from src.db.models.user import User
from src.db.repositories.studio_takes import TAKE_QUOTA_LOCK_NAMESPACE, StudioTakeRepository
from src.studio.errors import (
    IdempotencyConflict,
    IdempotencyKeyRequired,
    QuoteChanged,
    ShotNotFound,
    ShotPromptTooLong,
    ShotTakeLimit,
    StoryboardNotFound,
    StudioDocumentInvalid,
    TakesQueueFull,
)
from src.studio.services.storyboard import StoryboardService
from src.studio.services.take_cast import load_cast_render_info
from src.studio.services.track import TrackService
from src.studio.storyboard import ShotCast
from src.studio.takes import plan_shot
from tests.cast_support import cast_service, create_body, ref_in
from tests.integration.pg_locks import (
    wait_for_advisory_lock_waiter,
    wait_for_row_lock_waiter,
    wait_for_signal,
)
from tests.library_holds_support import make_holds
from tests.studio_takes_support import (
    PRODUCT,
    SHOT_LENGTHS_MS,
    TakeWorld,
    _board_document,
    make_settings,
)
from tests.timeline_support import committed_song, create_timeline

if TYPE_CHECKING:
    from uuid import UUID

    from src.api.services.studio_takes.request import RenderWrite

pytestmark = pytest.mark.asyncio


async def _quote(
    world: TakeWorld,
    *,
    scope: str = "missing",
    shot_ids: tuple[UUID, ...] = (),
    resolution: VideoResolution = VideoResolution.RES_720P,
    storyboard_id: UUID | None = None,
) -> tuple[int, list[tuple[str, int, int, int]]]:
    async with world.sessions()() as session:
        out = await world.service(session).quote(
            storyboard_id or world.storyboard_id,
            scope=scope,
            shot_ids=shot_ids,
            resolution=resolution,
            user_id=world.user_id,
            product_id=PRODUCT,
        )
    return out.total_tokens, [
        (item.mode.value, item.reference_count, item.duration_s, item.tokens) for item in out.takes
    ]


async def _render(
    world: TakeWorld,
    *,
    scope: str = "missing",
    shot_ids: tuple[UUID, ...] = (),
    resolution: VideoResolution = VideoResolution.RES_720P,
    key: str | None = None,
    expected: int | None = None,
    prompts: dict[UUID, str] | None = None,
    sources: dict[UUID, str] | None = None,
    storyboard_id: UUID | None = None,
) -> RenderWrite:
    if expected is None:
        expected, _ = await _quote(
            world,
            scope=scope,
            shot_ids=shot_ids,
            resolution=resolution,
            storyboard_id=storyboard_id,
        )
    async with world.sessions()() as session:
        write = await world.service(session).render(
            storyboard_id or world.storyboard_id,
            TakeCreate(
                scope=scope,  # type: ignore[arg-type]
                shot_ids=shot_ids,
                resolution=resolution,
                prompts=prompts,
                prompt_sources=sources,  # type: ignore[arg-type]
                expected_tokens=expected,
            ),
            idempotency_key=key or f"key-{uuid4().hex}",
            user_id=world.user_id,
            product_id=PRODUCT,
        )
        await session.commit()
    return write


async def _takes(world: TakeWorld) -> list[StudioShotTake]:
    async with world.sessions()() as session:
        rows = await session.execute(
            select(StudioShotTake)
            .where(StudioShotTake.user_id == world.user_id)
            .order_by(StudioShotTake.created_at, StudioShotTake.id)
            .execution_options(populate_existing=True)
        )
        return list(rows.scalars().all())


async def _shot_plan(world: TakeWorld, member_ids: set[UUID]):
    async with world.sessions()() as session:
        cast = await load_cast_render_info(
            session, member_ids, user_id=world.user_id, product_id=PRODUCT
        )
    scene, shot = next(
        (scene, shot)
        for scene in world.document.scenes
        for shot in scene.shots
        if shot.id == world.shot_ids[0]
    )
    return plan_shot(world.document, scene, shot, cast, model_min=2, model_max=30)


async def _other_storyboard(world: TakeWorld) -> tuple[UUID, list[UUID]]:
    """A second track/storyboard owned by the same user for cross-track key races."""
    song = await committed_song(world.hold, world.user)
    timeline, _ = await create_timeline(world.hold, song, song.complete(), make_current=True)
    shot_ids = [new_id() for _ in SHOT_LENGTHS_MS]
    async with world.sessions()() as session:
        saved = await StoryboardService(session).create(
            song.audio_id,
            world.user_id,
            PRODUCT,
            StoryboardCreate(
                content=_board_document(style="Other", shot_ids=shot_ids),
                timeline_id=timeline.id,
            ),
            origin=StudioStoryboardOrigin.USER,
        )
        await session.commit()
    return saved.out.id, shot_ids


async def _render_in_session(
    world: TakeWorld,
    session,
    *,
    storyboard_id: UUID,
    shot_id: UUID,
    key: str,
    expected: int | None = None,
):
    service = world.service(session)
    if expected is None:
        quote = await service.quote(
            storyboard_id,
            scope="shots",
            shot_ids=(shot_id,),
            resolution=VideoResolution.RES_720P,
            user_id=world.user_id,
            product_id=PRODUCT,
        )
        expected = quote.total_tokens
    return await service.render(
        storyboard_id,
        TakeCreate(
            scope="shots",
            shot_ids=(shot_id,),
            expected_tokens=expected,  # type: ignore[arg-type]
        ),
        idempotency_key=key,
        user_id=world.user_id,
        product_id=PRODUCT,
    )


async def _render_shots_in_session(
    world: TakeWorld,
    session,
    *,
    storyboard_id: UUID,
    shot_ids: tuple[UUID, ...],
    key: str,
):
    """Quote and queue several named shots without committing the caller's transaction."""
    service = world.service(session)
    quote = await service.quote(
        storyboard_id,
        scope="shots",
        shot_ids=shot_ids,
        resolution=VideoResolution.RES_720P,
        user_id=world.user_id,
        product_id=PRODUCT,
    )
    return await service.render(
        storyboard_id,
        TakeCreate(
            scope="shots",
            shot_ids=shot_ids,
            expected_tokens=quote.total_tokens,  # type: ignore[arg-type]
        ),
        idempotency_key=key,
        user_id=world.user_id,
        product_id=PRODUCT,
    )


async def test_shared_reference_changes_prompt_and_quote_without_changing_fingerprint(
    take_world: TakeWorld,
) -> None:
    shared = await take_world.hold.upload(take_world.user)
    unique = await take_world.hold.upload(take_world.user)
    async with take_world.sessions()() as session:
        mira = await cast_service(session).create(
            take_world.user_id,
            PRODUCT,
            create_body("Mira", references=[ref_in("Mira", shared)]),
        )
        lena = await cast_service(session).create(
            take_world.user_id,
            PRODUCT,
            create_body("Lena", references=[ref_in("Lena", shared)]),
        )
        await session.commit()
    document = take_world.with_cast(
        take_world.shot_ids[0], ShotCast(cast_member_id=mira.id), ShotCast(cast_member_id=lena.id)
    )
    take_world.storyboard_id = await take_world.new_storyboard(document)
    take_world.document = document
    before_fingerprint = take_world.fingerprint(take_world.shot_ids[0])
    before_plan = await _shot_plan(take_world, {mira.id, lena.id})
    before_quote = await _quote(take_world, scope="shots", shot_ids=(take_world.shot_ids[0],))
    (existing_take, _) = await take_world.take(take_world.shot_ids[0])

    async with take_world.sessions()() as session:
        await cast_service(session).change_reference(
            lena.id,
            lena.references[0].id,
            take_world.user_id,
            PRODUCT,
            CastReferencePatch(asset=format_asset_ref(LibraryAssetSource.UPLOAD, unique.id)),
        )
        await session.commit()

    after_fingerprint = take_world.fingerprint(take_world.shot_ids[0])
    after_plan = await _shot_plan(take_world, {mira.id, lena.id})
    after_quote = await _quote(take_world, scope="shots", shot_ids=(take_world.shot_ids[0],))
    async with take_world.sessions()() as session:
        listed = await take_world.service(session).shots(
            take_world.storyboard_id, take_world.user_id, PRODUCT
        )
    kept = next(take for take in listed.shots[0].takes if take.id == existing_take.id)

    assert before_plan.reference_ids and len(before_plan.reference_ids) == 1
    assert len(after_plan.reference_ids) == 2
    assert before_plan.prompt != after_plan.prompt
    assert before_quote[1][0][1] == 1
    assert after_quote[1][0][1] == 2
    assert before_fingerprint == after_fingerprint == existing_take.fingerprint
    assert listed.shots[0].fingerprint == before_fingerprint
    assert kept.usable is True


# -- the quote ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "resolution", [VideoResolution.RES_480P, VideoResolution.RES_720P, VideoResolution.RES_1080P]
)
async def test_the_quote_is_the_sum_of_the_pricing_quote_per_take(
    take_world: TakeWorld, resolution: VideoResolution
) -> None:
    member = await take_world.cast_member("Mira", references=3)
    document = take_world.with_cast(take_world.shot_ids[0], ShotCast(cast_member_id=member.id))
    take_world.storyboard_id = await take_world.new_storyboard(document)
    take_world.document = document

    total, items = await _quote(take_world, resolution=resolution)

    assert [(mode, refs, seconds) for mode, refs, seconds, _ in items] == [
        ("r2v", 3, 4),
        ("t2v", 0, 6),
        ("t2v", 0, 25),
        ("t2v", 0, 25),
    ]
    async with take_world.sessions()() as session:
        expected = [
            await PricingService().quote(
                "alibaba",
                mode,
                "wan3.0-video",
                n=1,
                source_media_count=refs,
                billed_seconds=seconds,
                video_resolution=resolution,
                session=session,
            )
            for mode, refs, seconds, _ in items
        ]
    assert [tokens for *_, tokens in items] == expected
    assert total == sum(expected)


async def test_a_quote_reads_and_writes_nothing(take_world: TakeWorld) -> None:
    before = await take_world.balance()
    total, items = await _quote(take_world)
    assert total > 0
    assert len(items) == 4
    assert await _takes(take_world) == []
    assert await take_world.balance() == before


async def test_scope_shots_prices_only_the_named_shots_and_an_unknown_one_is_404(
    take_world: TakeWorld,
) -> None:
    _, items = await _quote(take_world, scope="shots", shot_ids=(take_world.shot_ids[1],))
    assert [duration for _, _, duration, _ in items] == [6]
    with pytest.raises(ShotNotFound):
        await _quote(take_world, scope="shots", shot_ids=(uuid4(),))
    with pytest.raises(StoryboardNotFound):
        await _quote(take_world, storyboard_id=uuid4())


# -- queueing ----------------------------------------------------------------------------------


async def test_render_only_queues_and_never_calls_the_generation_service(
    take_world: TakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: object, **__: object) -> None:
        raise AssertionError("the request must not call GenerationService")

    monkeypatch.setattr(GenerationService, "generate", boom)
    member = await take_world.cast_member("Mira", references=3, appearance="Tall, red coat.")
    document = take_world.with_cast(take_world.shot_ids[0], ShotCast(cast_member_id=member.id))
    take_world.storyboard_id = await take_world.new_storyboard(document)
    take_world.document = document
    before = await take_world.balance()

    write = await _render(take_world)

    assert write.changed
    takes = await _takes(take_world)
    assert [take.shot_id for take in takes] == take_world.shot_ids  # document order
    assert {take.status for take in takes} == {"queued"}
    assert {take.job_id for take in takes} == {None}
    assert {take.prompt_source for take in takes} == {"template"}
    assert [take.mode for take in takes] == ["r2v", "t2v", "t2v", "t2v"]
    assert [take.duration_s for take in takes] == [4, 6, 25, 25]
    assert {take.resolution for take in takes} == {"720p"}
    assert {take.aspect_ratio for take in takes} == {"16:9"}
    first = takes[0]
    assert first.reference_count == 3
    assert len(first.reference_ids) == 3
    assert "Image 1–3 are Mira: Tall, red coat." in first.prompt
    assert first.prompt.startswith("Style: Soft 35mm film\nSetting: A grey harbour.")
    assert await take_world.balance() == before  # nothing is reserved at request time
    events = [p for _, t, p in take_world.bus.events if t.value == "studio.take.updated"]
    assert events == []  # publishing is the route's job, after its commit
    await _publish(take_world, write)
    published = [p for _, t, p in take_world.bus.events if t.value == "studio.take.updated"]
    assert {p.status for p in published} == {"queued"}
    assert {p.take_id for p in published} == {take.id for take in takes}


async def _publish(world: TakeWorld, write: RenderWrite) -> None:
    async with world.sessions()() as session:
        await world.service(session).publish(write)


async def test_the_take_records_the_exact_stored_total_of_its_quote(take_world: TakeWorld) -> None:
    total, items = await _quote(take_world)
    await _render(take_world, expected=total)
    assert [take.quoted_tokens for take in await _takes(take_world)] == [t for *_, t in items]


async def test_a_changed_price_is_409_quote_changed_and_writes_nothing(
    take_world: TakeWorld,
) -> None:
    total, _ = await _quote(take_world)
    with pytest.raises(QuoteChanged) as raised:
        await _render(take_world, expected=total - 1)
    assert raised.value.detail == {"total_tokens": total}
    assert await _takes(take_world) == []


async def test_a_balance_below_the_quote_is_402_and_writes_nothing(hold_world, db_engine) -> None:  # type: ignore[no-untyped-def]
    world = await TakeWorld.create(hold_world, db_engine, balance=5)
    try:
        with pytest.raises(InsufficientBalanceError):
            await _render(world)
        assert await _takes(world) == []
    finally:
        await world.cleanup()


async def test_the_same_key_and_body_replay_the_same_takes(take_world: TakeWorld) -> None:
    first = await _render(take_world, key="replay-me")
    second = await _render(take_world, key="replay-me", expected=first_total(first))
    assert second.changed is False
    assert [row.id for row in second.rows] == [row.id for row in first.rows]
    assert len(await _takes(take_world)) == 4


async def test_a_replay_shows_the_takes_as_they_are_now(take_world: TakeWorld) -> None:
    from sqlalchemy import update

    from src.core.uid import new_id
    from src.db.models.storage import GenerationJob

    first = await _render(take_world, key="now")
    sent = first.rows[0]
    async with take_world.sessions()() as session:
        job = GenerationJob(
            id=new_id(),
            user_id=take_world.user_id,
            product_id=PRODUCT,
            name="Take",
            prompt="p",
            status="running",
            generation_type="t2v",
            provider="alibaba",
            hidden_from_library=True,
        )
        session.add(job)
        await session.flush()
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.id == sent.id)
            .values(status="submitted", job_id=job.id)
        )
        await session.commit()

    replay = await _render(take_world, key="now", expected=first_total(first))

    assert replay.changed is False
    by_id = {take.id: take for take in replay.takes}
    assert (by_id[sent.id].status.value, by_id[sent.id].job_status) == ("submitted", "running")
    assert {take.status.value for take in replay.takes if take.id != sent.id} == {"queued"}


def first_total(write: RenderWrite) -> int:
    return sum(row.quoted_tokens for row in write.rows)


async def test_the_same_key_with_another_body_is_a_conflict(take_world: TakeWorld) -> None:
    first = await _render(take_world, key="shared")
    with pytest.raises(IdempotencyConflict):
        await _render(
            take_world,
            key="shared",
            scope="shots",
            shot_ids=(take_world.shot_ids[0],),
            expected=first.rows[0].quoted_tokens,
        )


async def test_one_key_two_tracks_serializes_as_one_request(take_world: TakeWorld) -> None:
    other_board, other_shots = await _other_storyboard(take_world)
    key = f"cross-track-{uuid4().hex}"
    second_started = asyncio.Event()
    outcome: list[str] = []

    async def second_request() -> None:
        async with take_world.sessions()() as session:
            second_started.set()
            try:
                await _render_in_session(
                    take_world,
                    session,
                    storyboard_id=other_board,
                    shot_id=other_shots[0],
                    key=key,
                )
                await session.commit()
                outcome.append("committed")
            except IdempotencyConflict:
                await session.rollback()
                outcome.append("conflict")

    async with take_world.sessions()() as first_session:
        first = await _render_in_session(
            take_world,
            first_session,
            storyboard_id=take_world.storyboard_id,
            shot_id=take_world.shot_ids[0],
            key=key,
        )
        task = asyncio.create_task(second_request())
        await wait_for_signal(second_started, task)
        await wait_for_row_lock_waiter(take_world.engine, relation="studio_take_requests")
        await first_session.commit()
    await asyncio.wait_for(task, timeout=10)

    async with take_world.sessions()() as session:
        request_ids = list(
            (
                await session.scalars(
                    select(StudioTakeRequest.id).where(
                        StudioTakeRequest.user_id == take_world.user_id,
                        StudioTakeRequest.idempotency_key == key,
                    )
                )
            ).all()
        )
        takes = list(
            (
                await session.scalars(
                    select(StudioShotTake).where(StudioShotTake.request_id.in_(request_ids))
                )
            ).all()
        )
    assert outcome == ["conflict"]
    assert len(request_ids) == 1
    assert [take.id for take in takes] == [first.rows[0].id]


async def test_same_key_same_body_concurrent_replays_the_committed_takes(
    take_world: TakeWorld,
) -> None:
    key = f"same-body-{uuid4().hex}"
    second_started = asyncio.Event()
    outcome: list[RenderWrite] = []

    async def second_request() -> None:
        async with take_world.sessions()() as session:
            second_started.set()
            write = await _render_in_session(
                take_world,
                session,
                storyboard_id=take_world.storyboard_id,
                shot_id=take_world.shot_ids[0],
                key=key,
            )
            await session.commit()
            outcome.append(write)

    async with take_world.sessions()() as first_session:
        first = await _render_in_session(
            take_world,
            first_session,
            storyboard_id=take_world.storyboard_id,
            shot_id=take_world.shot_ids[0],
            key=key,
        )
        task = asyncio.create_task(second_request())
        await wait_for_signal(second_started, task)
        await wait_for_row_lock_waiter(take_world.engine, relation="studio_take_requests")
        await first_session.commit()
    await asyncio.wait_for(task, timeout=10)

    assert len(outcome) == 1
    assert outcome[0].changed is False
    assert [row.id for row in outcome[0].rows] == [first.rows[0].id]


async def test_same_key_same_body_can_be_claimed_after_the_first_transaction_rolls_back(
    take_world: TakeWorld,
) -> None:
    key = f"rollback-{uuid4().hex}"
    second_started = asyncio.Event()
    outcome: list[RenderWrite] = []

    async def second_request() -> None:
        async with take_world.sessions()() as session:
            second_started.set()
            write = await _render_in_session(
                take_world,
                session,
                storyboard_id=take_world.storyboard_id,
                shot_id=take_world.shot_ids[0],
                key=key,
            )
            await session.commit()
            outcome.append(write)

    async with take_world.sessions()() as first_session:
        first = await _render_in_session(
            take_world,
            first_session,
            storyboard_id=take_world.storyboard_id,
            shot_id=take_world.shot_ids[0],
            key=key,
        )
        first_id = first.rows[0].id
        task = asyncio.create_task(second_request())
        await wait_for_signal(second_started, task)
        await wait_for_row_lock_waiter(take_world.engine, relation="studio_take_requests")
        await first_session.rollback()
    await asyncio.wait_for(task, timeout=10)

    assert first.rows
    assert len(outcome) == 1
    assert outcome[0].changed is True
    assert outcome[0].rows[0].id != first_id
    assert len(await _takes(take_world)) == 1


async def test_queue_limit_serializes_different_tracks_for_one_user(
    take_world: TakeWorld,
) -> None:
    other_board, other_shots = await _other_storyboard(take_world)
    take_world.settings = make_settings(studio_takes_queued_per_user=3)
    first_key = f"quota-a-{uuid4().hex}"
    second_key = f"quota-b-{uuid4().hex}"
    second_started = asyncio.Event()
    outcome: list[str] = []

    async def second_request() -> None:
        async with take_world.sessions()() as session:
            second_started.set()
            try:
                await _render_shots_in_session(
                    take_world,
                    session,
                    storyboard_id=other_board,
                    shot_ids=tuple(other_shots[:2]),
                    key=second_key,
                )
            except TakesQueueFull:
                await session.rollback()
                outcome.append("full")
                return
            await session.commit()
            outcome.append("committed")

    async with take_world.sessions()() as first_session:
        first = await _render_shots_in_session(
            take_world,
            first_session,
            storyboard_id=take_world.storyboard_id,
            shot_ids=tuple(take_world.shot_ids[:2]),
            key=first_key,
        )
        task = asyncio.create_task(second_request())
        await wait_for_signal(second_started, task)
        await wait_for_advisory_lock_waiter(take_world.engine, namespace=TAKE_QUOTA_LOCK_NAMESPACE)
        await first_session.commit()
    await asyncio.wait_for(task, timeout=10)

    async with take_world.sessions()() as session:
        requests = list(
            (
                await session.scalars(
                    select(StudioTakeRequest).where(StudioTakeRequest.user_id == take_world.user_id)
                )
            ).all()
        )
        takes = list(
            (
                await session.scalars(
                    select(StudioShotTake).where(StudioShotTake.user_id == take_world.user_id)
                )
            ).all()
        )

    assert outcome == ["full"]
    assert len(first.rows) == len(takes) == 2
    assert [request.idempotency_key for request in requests] == [first_key]
    assert {take.request_id for take in takes} == {first.rows[0].request_id}


async def test_queue_limit_allows_exact_boundary_then_rejects_one_more(
    take_world: TakeWorld,
) -> None:
    other_board, other_shots = await _other_storyboard(take_world)
    take_world.settings = make_settings(studio_takes_queued_per_user=4)
    second_started = asyncio.Event()
    outcome: list[str] = []

    async def second_request() -> None:
        async with take_world.sessions()() as session:
            second_started.set()
            write = await _render_shots_in_session(
                take_world,
                session,
                storyboard_id=other_board,
                shot_ids=tuple(other_shots[:2]),
                key=f"boundary-b-{uuid4().hex}",
            )
            await session.commit()
            outcome.append(f"committed:{len(write.rows)}")

    async with take_world.sessions()() as first_session:
        await _render_shots_in_session(
            take_world,
            first_session,
            storyboard_id=take_world.storyboard_id,
            shot_ids=tuple(take_world.shot_ids[:2]),
            key=f"boundary-a-{uuid4().hex}",
        )
        task = asyncio.create_task(second_request())
        await wait_for_signal(second_started, task)
        await wait_for_advisory_lock_waiter(take_world.engine, namespace=TAKE_QUOTA_LOCK_NAMESPACE)
        await first_session.commit()
    await asyncio.wait_for(task, timeout=10)

    assert outcome == ["committed:2"]
    assert len(await _takes(take_world)) == 4
    with pytest.raises(TakesQueueFull):
        await _render(
            take_world,
            scope="shots",
            shot_ids=(take_world.shot_ids[2],),
        )


async def test_take_quota_lock_does_not_serialize_another_user(
    take_world: TakeWorld,
) -> None:
    take_world.settings = make_settings(studio_takes_queued_per_user=3)
    other_world = await TakeWorld.create(
        take_world.hold,
        take_world.engine,
        studio_takes_queued_per_user=3,
    )
    try:
        async with take_world.sessions()() as first_session:
            await _render_shots_in_session(
                take_world,
                first_session,
                storyboard_id=take_world.storyboard_id,
                shot_ids=tuple(take_world.shot_ids[:2]),
                key=f"other-user-a-{uuid4().hex}",
            )
            second = await asyncio.wait_for(
                _render(
                    other_world,
                    scope="shots",
                    shot_ids=(other_world.shot_ids[0],),
                ),
                timeout=5,
            )
            assert len(second.rows) == 1
    finally:
        await other_world.cleanup()


async def test_take_quota_lock_is_released_when_render_fails(
    take_world: TakeWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_board, other_shots = await _other_storyboard(take_world)
    take_world.settings = make_settings(studio_takes_queued_per_user=3)
    original_count = StudioTakeRepository.count_in_flight_for_owner
    failure_injected = False

    async def fail_after_quota_lock(repository, *, user_id, product_id):
        nonlocal failure_injected
        if not failure_injected:
            failure_injected = True
            raise QuoteChanged(1)
        return await original_count(repository, user_id=user_id, product_id=product_id)

    monkeypatch.setattr(StudioTakeRepository, "count_in_flight_for_owner", fail_after_quota_lock)
    second_started = asyncio.Event()
    second_key = f"quota-retry-{uuid4().hex}"
    outcome: list[int] = []

    async def second_request() -> None:
        async with take_world.sessions()() as session:
            second_started.set()
            write = await _render_shots_in_session(
                take_world,
                session,
                storyboard_id=other_board,
                shot_ids=tuple(other_shots[:2]),
                key=second_key,
            )
            await session.commit()
            outcome.append(len(write.rows))

    async with take_world.sessions()() as first_session:
        with pytest.raises(QuoteChanged):
            await _render_shots_in_session(
                take_world,
                first_session,
                storyboard_id=take_world.storyboard_id,
                shot_ids=tuple(take_world.shot_ids[:2]),
                key=f"quota-failure-{uuid4().hex}",
            )
        task = asyncio.create_task(second_request())
        await wait_for_signal(second_started, task)
        await wait_for_advisory_lock_waiter(take_world.engine, namespace=TAKE_QUOTA_LOCK_NAMESPACE)
        await first_session.rollback()
    await asyncio.wait_for(task, timeout=10)

    assert failure_injected
    assert outcome == [2]
    assert len(await _takes(take_world)) == 2
    async with take_world.sessions()() as session:
        request_keys = list(
            (
                await session.scalars(
                    select(StudioTakeRequest.idempotency_key).where(
                        StudioTakeRequest.user_id == take_world.user_id
                    )
                )
            ).all()
        )
    assert request_keys == [second_key]


async def test_empty_request_reserves_and_replays_its_key(take_world: TakeWorld) -> None:
    await _render(take_world, key="cover-all")
    empty_body = TakeCreate(scope="missing", expected_tokens=0)
    async with take_world.sessions()() as session:
        empty = await take_world.service(session).render(
            take_world.storyboard_id,
            empty_body,
            idempotency_key="empty-key",
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )
        await session.commit()
    async with take_world.sessions()() as session:
        replay = await take_world.service(session).render(
            take_world.storyboard_id,
            empty_body,
            idempotency_key="empty-key",
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )
        await session.commit()
        request_count = await session.scalar(
            select(func.count())
            .select_from(StudioTakeRequest)
            .where(
                StudioTakeRequest.user_id == take_world.user_id,
                StudioTakeRequest.idempotency_key == "empty-key",
            )
        )
    assert empty.rows == replay.rows == ()
    assert empty.changed is replay.changed is False
    assert request_count == 1

    with pytest.raises(IdempotencyConflict):
        async with take_world.sessions()() as session:
            await take_world.service(session).render(
                take_world.storyboard_id,
                TakeCreate(scope="shots", shot_ids=(take_world.shot_ids[0],), expected_tokens=0),
                idempotency_key="empty-key",
                user_id=take_world.user_id,
                product_id=PRODUCT,
            )


async def test_a_402_request_releases_its_key_for_a_retry(hold_world, db_engine) -> None:  # type: ignore[no-untyped-def]
    world = await TakeWorld.create(hold_world, db_engine, balance=5)
    key = f"top-up-{uuid4().hex}"
    try:
        total, _ = await _quote(world, scope="shots", shot_ids=(world.shot_ids[0],))
        with pytest.raises(InsufficientBalanceError):
            await _render(
                world, scope="shots", shot_ids=(world.shot_ids[0],), key=key, expected=total
            )
        async with world.sessions()() as session:
            await BillingService().admin_adjust(
                world.account_id,
                1_000,
                world.user_id,
                description="test top-up",
                session=session,
                product_id=PRODUCT,
            )
            await session.commit()
        retried = await _render(
            world, scope="shots", shot_ids=(world.shot_ids[0],), key=key, expected=total
        )
        assert len(retried.rows) == 1
        assert len(await _takes(world)) == 1
    finally:
        await world.cleanup()


async def test_replay_after_take_deletion_keeps_the_key_reserved(take_world: TakeWorld) -> None:
    first = await _render(take_world, key="delete-one")
    request_id = first.rows[0].request_id
    async with take_world.sessions()() as session:
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.request_id == request_id)
            .values(status="failed", error_code="internal_error")
        )
        await session.commit()
    async with take_world.sessions()() as session:
        await take_world.service(session).delete(first.rows[0].id, take_world.user_id, PRODUCT)
        await session.commit()

    replay = await _render(take_world, key="delete-one", expected=first_total(first))
    assert replay.changed is False
    assert len(replay.rows) == 3
    with pytest.raises(IdempotencyConflict):
        await _render(
            take_world,
            key="delete-one",
            scope="shots",
            shot_ids=(take_world.shot_ids[0],),
            expected=0,
        )


async def test_track_cascade_keeps_request_and_user_cascade_removes_both(
    take_world: TakeWorld,
) -> None:
    other_board, other_shots = await _other_storyboard(take_world)
    track_write = await _render(take_world, key="track-cascade")
    user_write = await _render(
        take_world,
        scope="shots",
        shot_ids=(other_shots[0],),
        key="user-cascade",
        storyboard_id=other_board,
    )
    track_request_id = track_write.rows[0].request_id
    user_request_id = user_write.rows[0].request_id
    async with take_world.sessions()() as session:
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.request_id.in_((track_request_id, user_request_id)))
            .values(status="failed", error_code="internal_error")
        )
        await TrackService(session, make_holds(session)).delete(
            take_world.track_id, take_world.user_id, PRODUCT
        )
        await session.commit()

    async with take_world.sessions()() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StudioTakeRequest)
                .where(StudioTakeRequest.id == track_request_id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StudioShotTake)
                .where(StudioShotTake.request_id == track_request_id)
            )
            == 0
        )
        # The test pricing rows reference the user; remove them so the user-delete cascade can run.
        await session.execute(
            delete(PricingRule).where(PricingRule.created_by == take_world.user_id)
        )
        await session.commit()

    # Ledger rows are append-only in normal operation. The fixture uses the replica role for
    # cleanup, then a fresh transaction restores FK cascades for the actual user deletion.
    async with take_world.sessions()() as session:
        await session.execute(text("SET LOCAL session_replication_role = 'replica'"))
        await session.execute(
            delete(TokenTransaction).where(TokenTransaction.account_id == take_world.account_id)
        )
        await session.commit()

    async with take_world.sessions()() as session:
        await session.execute(delete(User).where(User.id == take_world.user_id))
        await session.commit()

    async with take_world.sessions()() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StudioTakeRequest)
                .where(StudioTakeRequest.user_id == take_world.user_id)
            )
            == 0
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(StudioShotTake)
                .where(StudioShotTake.user_id == take_world.user_id)
            )
            == 0
        )


@pytest.mark.parametrize("key", [None, "", "  ", "k" * 129])
async def test_an_idempotency_key_is_required(take_world: TakeWorld, key: str | None) -> None:
    total, _ = await _quote(take_world)
    async with take_world.sessions()() as session:
        with pytest.raises(IdempotencyKeyRequired):
            await take_world.service(session).render(
                take_world.storyboard_id,
                TakeCreate(scope="missing", expected_tokens=total),
                idempotency_key=key,
                user_id=take_world.user_id,
                product_id=PRODUCT,
            )


async def test_scope_shots_renders_only_the_named_shots(take_world: TakeWorld) -> None:
    named = (take_world.shot_ids[2], take_world.shot_ids[0])
    await _render(take_world, scope="shots", shot_ids=named)
    assert [take.shot_id for take in await _takes(take_world)] == [
        take_world.shot_ids[0],
        take_world.shot_ids[2],
    ]


async def test_an_unknown_shot_is_404_and_nothing_is_queued(take_world: TakeWorld) -> None:
    with pytest.raises(ShotNotFound):
        await _render(take_world, scope="shots", shot_ids=(uuid4(),), expected=0)
    assert await _takes(take_world) == []


async def test_nothing_missing_queues_nothing(take_world: TakeWorld) -> None:
    await _render(take_world)
    again = await _render(take_world)
    assert again.rows == ()
    assert len(await _takes(take_world)) == 4


async def test_missing_scope_respects_the_requested_resolution(take_world: TakeWorld) -> None:
    shot_id = take_world.shot_ids[0]
    await take_world.take(shot_id, resolution=VideoResolution.RES_720P)

    async with take_world.sessions()() as session:
        service = take_world.service(session)
        high = await service.quote(
            take_world.storyboard_id,
            scope="missing",
            shot_ids=(),
            resolution=VideoResolution.RES_1080P,
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )
        low = await service.quote(
            take_world.storyboard_id,
            scope="missing",
            shot_ids=(),
            resolution=VideoResolution.RES_720P,
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )

    assert len(high.takes) == 4
    assert shot_id in {take.shot_id for take in high.takes}
    assert len(low.takes) == 3
    assert shot_id not in {take.shot_id for take in low.takes}


async def test_a_higher_resolution_take_covers_same_and_lower_missing_requests(
    take_world: TakeWorld,
) -> None:
    shot_id = take_world.shot_ids[0]
    await take_world.take(shot_id, resolution=VideoResolution.RES_1080P)

    for resolution in (VideoResolution.RES_720P, VideoResolution.RES_1080P):
        async with take_world.sessions()() as session:
            quote = await take_world.service(session).quote(
                take_world.storyboard_id,
                scope="missing",
                shot_ids=(),
                resolution=resolution,
                user_id=take_world.user_id,
                product_id=PRODUCT,
            )
        assert len(quote.takes) == 3
        assert shot_id not in {take.shot_id for take in quote.takes}


async def test_a_queued_lower_resolution_take_does_not_cover_a_higher_request(
    take_world: TakeWorld,
) -> None:
    shot_id = take_world.shot_ids[0]
    await take_world.take(shot_id, status="queued", resolution=VideoResolution.RES_720P)

    async with take_world.sessions()() as session:
        quote = await take_world.service(session).quote(
            take_world.storyboard_id,
            scope="missing",
            shot_ids=(),
            resolution=VideoResolution.RES_1080P,
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )
    assert len(quote.takes) == 4
    assert shot_id in {take.shot_id for take in quote.takes}


async def test_missing_render_matches_higher_resolution_quote_and_keeps_old_take_usable(
    take_world: TakeWorld,
) -> None:
    shot_id = take_world.shot_ids[0]
    old_take, _ = await take_world.take(shot_id, resolution=VideoResolution.RES_720P)
    write = await _render(take_world, resolution=VideoResolution.RES_1080P)

    assert {take.resolution for take in write.rows} == {"1080p"}
    assert shot_id in {take.shot_id for take in write.rows}
    assert any(
        take.id == old_take.id and take.resolution == "720p" for take in await _takes(take_world)
    )
    async with take_world.sessions()() as session:
        shots = await take_world.service(session).shots(
            take_world.storyboard_id, take_world.user_id, PRODUCT
        )
    listed = next(item for item in shots.shots if item.shot_id == shot_id)
    assert next(take for take in listed.takes if take.id == old_take.id).usable is True


async def test_scope_shots_still_renders_at_requested_resolution_when_better_take_exists(
    take_world: TakeWorld,
) -> None:
    shot_id = take_world.shot_ids[0]
    await take_world.take(shot_id, resolution=VideoResolution.RES_1080P)

    write = await _render(
        take_world,
        scope="shots",
        shot_ids=(shot_id,),
        resolution=VideoResolution.RES_720P,
    )

    assert len(write.rows) == 1
    assert write.rows[0].shot_id == shot_id
    assert write.rows[0].resolution == "720p"


async def test_a_deleted_cast_member_is_422_at_the_shots_path(take_world: TakeWorld) -> None:
    ghost = uuid4()
    document = take_world.with_cast(take_world.shot_ids[1], ShotCast(cast_member_id=ghost))
    # A storyboard cannot be written naming cast that is gone, so write it while it exists.
    member = await take_world.cast_member("Soon gone", references=1)
    document = take_world.with_cast(take_world.shot_ids[1], ShotCast(cast_member_id=member.id))
    board = await take_world.new_storyboard(document)
    async with take_world.sessions()() as session:
        from tests.cast_support import cast_service

        await cast_service(session).delete(member.id, take_world.user_id, PRODUCT)
        await session.commit()
    with pytest.raises(StudioDocumentInvalid) as raised:
        await _quote(take_world, storyboard_id=board)
    assert [(issue.path, issue.code) for issue in raised.value.issues] == [
        ("scenes[0].shots[1].cast[0].cast_member_id", "cast_member_not_found")
    ]
    with pytest.raises(StudioDocumentInvalid):
        await _render(take_world, storyboard_id=board, expected=0)
    assert await _takes(take_world) == []


# -- prompts ------------------------------------------------------------------------------------


async def test_an_edited_prompt_is_sent_as_given_with_its_source(take_world: TakeWorld) -> None:
    shot = take_world.shot_ids[0]
    await _render(
        take_world,
        scope="shots",
        shot_ids=(shot, take_world.shot_ids[1]),
        prompts={shot: "  A heron lifts off.  "},
        sources={shot: "ai"},
    )
    by_shot = {take.shot_id: take for take in await _takes(take_world)}
    assert by_shot[shot].prompt == "A heron lifts off."
    assert by_shot[shot].prompt_source == "ai"
    assert by_shot[take_world.shot_ids[1]].prompt_source == "template"


async def _bad_render(world: TakeWorld, **fields: object) -> StudioDocumentInvalid:
    async with world.sessions()() as session:
        with pytest.raises(StudioDocumentInvalid) as raised:
            await world.service(session).render(
                world.storyboard_id,
                TakeCreate(expected_tokens=0, **fields),  # type: ignore[arg-type]
                idempotency_key="k",
                user_id=world.user_id,
                product_id=PRODUCT,
            )
    return raised.value


async def test_prompts_and_their_sources_must_fit_the_shots(take_world: TakeWorld) -> None:
    first, other = take_world.shot_ids[0], take_world.shot_ids[1]
    cases = {
        "a prompt without its source": (
            {"scope": "shots", "shot_ids": (first,), "prompts": {first: "p"}},
            (f"prompt_sources[{first}]", "required"),
        ),
        "a source without its prompt": (
            {"scope": "shots", "shot_ids": (first,), "prompt_sources": {first: "edited"}},
            (f"prompt_sources[{first}]", "unknown_shot"),
        ),
        "a prompt for a shot that is not rendered": (
            {
                "scope": "shots",
                "shot_ids": (first,),
                "prompts": {other: "p"},
                "prompt_sources": {other: "ai"},
            },
            (f"prompts[{other}]", "unknown_shot"),
        ),
        "a blank prompt": (
            {
                "scope": "shots",
                "shot_ids": (first,),
                "prompts": {first: "   "},
                "prompt_sources": {first: "edited"},
            },
            (f"prompts[{first}]", "empty_after_normalization"),
        ),
        "prompts with scope missing": (
            {"scope": "missing", "prompts": {first: "p"}, "prompt_sources": {first: "ai"}},
            ("prompts", "not_allowed_for_missing"),
        ),
        "shots with scope missing": (
            {"scope": "missing", "shot_ids": (first,)},
            ("shot_ids", "not_allowed_for_missing"),
        ),
        "scope shots without shots": ({"scope": "shots"}, ("shot_ids", "too_few_items")),
        "a shot named twice": (
            {"scope": "shots", "shot_ids": (first, first)},
            ("shot_ids[1]", "duplicate_shot"),
        ),
    }
    for name, (fields, expected) in cases.items():
        error = await _bad_render(take_world, **fields)
        assert expected in [(i.path, i.code) for i in error.issues], name
    assert await _takes(take_world) == []


async def test_a_prompt_that_grows_past_the_limit_when_normalized_is_never_truncated(
    take_world: TakeWorld,
) -> None:
    shot = take_world.shot_ids[0]
    with pytest.raises(ShotPromptTooLong):
        # U+0958 expands to two code points under NFC: 3,000 characters pass the wire limit and
        # are 6,000 after normalization.
        await _render(
            take_world,
            scope="shots",
            shot_ids=(shot,),
            prompts={shot: "क़" * 3000},
            sources={shot: "edited"},
            expected=0,
        )
    assert await _takes(take_world) == []


# -- limits -------------------------------------------------------------------------------------


async def test_a_user_cannot_have_more_takes_queued_than_the_limit(hold_world, db_engine) -> None:  # type: ignore[no-untyped-def]
    world = await TakeWorld.create(hold_world, db_engine)
    world.settings = make_settings(studio_takes_queued_per_user=5)
    try:
        await _render(world, scope="shots", shot_ids=tuple(world.shot_ids[:3]))
        with pytest.raises(TakesQueueFull) as raised:
            await _render(world, scope="shots", shot_ids=tuple(world.shot_ids[:3]))
        assert raised.value.detail == {"limit": 5}
        assert len(await _takes(world)) == 3
    finally:
        await world.cleanup()


async def test_finished_takes_do_not_count_against_the_queue_limit(hold_world, db_engine) -> None:  # type: ignore[no-untyped-def]
    world = await TakeWorld.create(hold_world, db_engine)
    world.settings = make_settings(studio_takes_queued_per_user=2)
    try:
        await world.take(world.shot_ids[0])
        await world.take(world.shot_ids[1], status="failed")
        await _render(world, scope="shots", shot_ids=tuple(world.shot_ids[2:]))
        assert len(await _takes(world)) == 4
    finally:
        await world.cleanup()


async def test_a_shot_keeps_at_most_the_per_shot_limit_of_takes(hold_world, db_engine) -> None:  # type: ignore[no-untyped-def]
    world = await TakeWorld.create(hold_world, db_engine)
    world.settings = make_settings(studio_takes_per_shot=2)
    shot = world.shot_ids[0]
    try:
        await _render(world, scope="shots", shot_ids=(shot,))
        await _render(world, scope="shots", shot_ids=(shot,))
        with pytest.raises(ShotTakeLimit) as raised:
            await _render(world, scope="shots", shot_ids=(shot,))
        assert raised.value.detail == {"limit": 2}
        assert len(await _takes(world)) == 2
    finally:
        await world.cleanup()


async def test_a_take_is_one_row_per_shot_per_request(take_world: TakeWorld) -> None:
    await _render(take_world, key="one")
    async with take_world.sessions()() as session:
        request_id = await session.scalar(
            select(StudioTakeRequest.id).where(
                StudioTakeRequest.user_id == take_world.user_id,
                StudioTakeRequest.idempotency_key == "one",
            )
        )
        assert request_id is not None
        count = await session.scalar(
            select(func.count())
            .select_from(StudioShotTake)
            .where(StudioShotTake.request_id == request_id)
        )
        distinct = await session.scalar(
            text("SELECT count(DISTINCT shot_id) FROM studio_shot_takes WHERE request_id = :id"),
            {"id": request_id},
        )
    assert count == distinct == 4
