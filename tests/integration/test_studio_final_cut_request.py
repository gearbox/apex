"""The request side of a final cut: readiness, size, price, dedup, keys and caps (S4c)."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from msgspec.structs import replace
from sqlalchemy import select, text, update

from src.api.schemas.studio_final_cuts import FinalCutCreate
from src.api.services.billing_errors import InsufficientBalanceError
from src.core.enums import (
    StudioFinalCutProblemCode,
    StudioFinalCutShotReason,
    StudioFinalCutStatus,
    VideoResolution,
)
from src.db.models.billing import TokenTransaction
from src.db.models.storage import GenerationJob
from src.db.models.studio import StudioFinalCutRequest
from src.studio.errors import (
    FinalCutLimit,
    FinalCutNotReady,
    FinalCutQueueFull,
    FinalCutTooLarge,
    IdempotencyConflict,
    IdempotencyKeyRequired,
    QuoteChanged,
    StoryboardIncomplete,
    StoryboardNotFound,
)
from tests.db_locks import backend_pid, wait_until_blocked
from tests.studio_final_cut_support import PRODUCT, CutWorld

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from src.api.services.studio_final_cuts.request import FinalCutWrite
    from src.studio.storyboard import StoryboardDocument
    from tests.library_holds_support import HoldWorld

pytestmark = pytest.mark.asyncio


def _configure(world: CutWorld, **settings: object) -> None:
    """Change the world's settings (``model_copy`` skips the field bounds on purpose)."""
    world.takes.settings = world.takes.settings.model_copy(update=settings)


async def _ledger(world: CutWorld, cut_id: UUID) -> list[tuple[str, int]]:
    async with world.sessions()() as session:
        rows = await session.execute(
            select(TokenTransaction.transaction_type, TokenTransaction.amount)
            .where(TokenTransaction.job_id == cut_id)
            .order_by(TokenTransaction.created_at)
        )
        return [(kind, amount) for kind, amount in rows.all()]


def _without_last_shot(document: StoryboardDocument) -> StoryboardDocument:
    last = document.scenes[-1]
    return replace(document, scenes=(document.scenes[0], replace(last, shots=last.shots[:-1])))


def _retitled(document: StoryboardDocument, title: str) -> StoryboardDocument:
    """Another version with the same shots (a scene title is not part of a shot's fingerprint)."""
    first, *rest = document.scenes
    return replace(document, scenes=(replace(first, title=title), *rest))


# -- readiness -----------------------------------------------------------------------------------


async def test_readiness_reasons_match_between_quote_and_request(cut_world: CutWorld) -> None:
    takes = await cut_world.ready()
    unpicked, edited, gone, _ = cut_world.shot_ids
    await cut_world.pick(unpicked, None)
    board = await cut_world.takes.new_storyboard(
        cut_world.takes.edited(edited, description="A different picture of the water.")
    )
    async with cut_world.sessions()() as session, session.begin():
        await session.execute(
            update(GenerationJob)
            .where(GenerationJob.id == takes[2][0].job_id)
            .values(is_deleted=True)
        )
    expected = [
        (unpicked, StudioFinalCutShotReason.NO_PICK),
        (edited, StudioFinalCutShotReason.PICK_OUT_OF_DATE),
        (gone, StudioFinalCutShotReason.TAKE_UNAVAILABLE),
    ]

    quote = await cut_world.quote(storyboard_id=board)

    assert not quote.ready
    assert [problem.code for problem in quote.problems] == [
        StudioFinalCutProblemCode.SHOTS_NOT_READY
    ]
    assert [(item.shot_id, item.reason) for item in quote.problems[0].shots or []] == expected
    with pytest.raises(FinalCutNotReady) as refused:
        await cut_world.request(storyboard_id=board)
    assert refused.value.detail == {
        "shots": [{"shot_id": str(shot), "reason": reason.value} for shot, reason in expected]
    }
    assert await cut_world.cuts() == []


async def test_an_incomplete_storyboard_is_refused(cut_world: CutWorld) -> None:
    await cut_world.ready()
    board = await cut_world.takes.new_storyboard(_without_last_shot(cut_world.takes.document))

    quote = await cut_world.quote(storyboard_id=board)

    assert [problem.code for problem in quote.problems] == [
        StudioFinalCutProblemCode.STORYBOARD_INCOMPLETE
    ]
    with pytest.raises(StoryboardIncomplete):
        await cut_world.request(storyboard_id=board)
    assert await cut_world.cuts() == []


async def test_a_storyboard_without_picks_has_no_default(cut_world: CutWorld) -> None:
    quote = await cut_world.quote()

    assert quote.default_resolution is None
    assert (quote.resolution, quote.width, quote.height, quote.estimated_max_bytes) == (
        None,
        None,
        None,
        None,
    )
    assert quote.duration_ms == 60_000
    assert quote.price_tokens == 1
    with pytest.raises(StoryboardNotFound):
        await cut_world.quote(storyboard_id=uuid4())


# -- resolution and size -------------------------------------------------------------------------


async def test_default_resolution_is_the_lowest_pick(cut_world: CutWorld) -> None:
    high, low = VideoResolution.RES_1080P, VideoResolution.RES_720P
    await cut_world.ready(resolutions=(high, low, high, high))

    quote = await cut_world.quote()
    asked = await cut_world.quote(resolution=high)

    assert (quote.default_resolution, quote.resolution) == (low, low)
    assert (quote.width, quote.height) == (1280, 720)
    assert (asked.default_resolution, asked.resolution) == (low, high)
    assert (asked.width, asked.height) == (1920, 1080)
    by_default = await cut_world.request()
    by_choice = await cut_world.request(resolution=high)
    assert (by_default.row.resolution, by_default.row.width) == ("720p", 1280)
    assert (by_choice.row.resolution, by_choice.row.width) == ("1080p", 1920)


async def test_too_large_cut_is_refused_before_billing(cut_world: CutWorld) -> None:
    await cut_world.ready(resolutions=(VideoResolution.RES_1080P,) * 4)
    _configure(cut_world, studio_final_cut_max_mb=30)  # 60 s of 1080p may reach ~37 MiB
    before = await cut_world.balance()

    quote = await cut_world.quote()
    fits = await cut_world.quote(resolution=VideoResolution.RES_720P)

    assert [problem.code for problem in quote.problems] == [StudioFinalCutProblemCode.TOO_LARGE]
    assert quote.estimated_max_bytes == 38_940_000
    assert fits.ready
    with pytest.raises(FinalCutTooLarge) as refused:
        await cut_world.request()
    assert refused.value.detail == {
        "estimated_max_bytes": 38_940_000,
        "max_bytes": 30 * 1024 * 1024,
    }
    assert await cut_world.cuts() == []
    assert await cut_world.balance() == before


# -- price ---------------------------------------------------------------------------------------


async def test_cut_price_is_reserved_and_quoted(cut_world: CutWorld) -> None:
    await cut_world.ready()
    _configure(cut_world, studio_final_cut_price_tokens=5)
    before = await cut_world.balance()

    assert (await cut_world.quote()).price_tokens == 5
    with pytest.raises(QuoteChanged) as changed:
        await cut_world.request(expected_tokens=1)
    assert changed.value.detail == {"total_tokens": 5}
    assert await cut_world.cuts() == []

    write = await cut_world.request(expected_tokens=5)

    assert write.created
    assert write.row.price_tokens == 5
    assert write.row.billing_account_id == cut_world.takes.account_id
    assert await cut_world.balance() == before - 5
    assert await _ledger(cut_world, write.row.id) == [("debit", -5)]
    events = [
        (t.value, p) for _, t, p in cut_world.bus.events if t.value.startswith("studio.final")
    ]
    assert [(name, payload.status) for name, payload in events] == [
        ("studio.final_cut.updated", "queued")
    ]
    assert [event.delta for event in cut_world.bus.balance_events] == [-5]


async def test_a_balance_that_does_not_cover_the_price_queues_nothing(
    hold_world: HoldWorld, db_engine: AsyncEngine
) -> None:
    world = await CutWorld.create(hold_world, db_engine, balance=0)
    try:
        await world.ready()

        with pytest.raises(InsufficientBalanceError):
            await world.request()

        assert await world.cuts() == []
        assert world.bus.events == []
    finally:
        await world.cleanup()


async def test_a_free_cut_reserves_nothing(cut_world: CutWorld) -> None:
    await cut_world.ready()
    _configure(cut_world, studio_final_cut_price_tokens=0)
    before = await cut_world.balance()

    write = await cut_world.request(expected_tokens=0)

    assert (write.row.price_tokens, write.row.billing_account_id) == (0, None)
    assert await _ledger(cut_world, write.row.id) == []
    assert await cut_world.balance() == before


# -- de-duplication and idempotency ----------------------------------------------------------------


async def test_identical_plan_returns_the_existing_cut_without_charge(cut_world: CutWorld) -> None:
    await cut_world.ready()
    first = await cut_world.request()
    after_first = await cut_world.balance()

    quote = await cut_world.quote()
    again = await cut_world.request(expected_tokens=999)  # ignored: nothing is charged

    assert quote.existing_cut_id == first.row.id
    assert quote.price_tokens == 0
    assert not again.created
    assert again.row.id == first.row.id
    assert await cut_world.balance() == after_first
    assert len(await cut_world.cuts()) == 1

    # Finished with its video: still the same cut. Without the video: a new one.
    async with cut_world.sessions()() as session, session.begin():
        video = await cut_world.takes.hold.upload(cut_world.takes.user, content_type="video/mp4")
        hold = await session.execute(
            text("SELECT hold_id FROM studio_track_audio WHERE id = :id"),
            {"id": cut_world.audio_id},
        )
        await session.execute(
            text(
                "UPDATE studio_final_cuts SET status = 'completed', video_upload_id = :video, "
                "hold_id = :hold, completed_at = now() WHERE id = :id"
            ),
            {"video": video.id, "hold": hold.scalar_one(), "id": first.row.id},
        )
    assert (await cut_world.request()).row.id == first.row.id
    async with cut_world.sessions()() as session, session.begin():
        # The video's row is gone (the foreign key forbids it, so bypass the triggers).
        await session.execute(text("SET LOCAL session_replication_role = 'replica'"))
        await session.execute(text("DELETE FROM user_images WHERE id = :id"), {"id": video.id})

    fresh = await cut_world.request()

    assert fresh.created
    assert fresh.row.id != first.row.id
    async with cut_world.sessions()() as session, session.begin():
        await session.execute(
            text("DELETE FROM studio_final_cuts WHERE id = :id"), {"id": first.row.id}
        )


async def test_another_resolution_or_another_pick_is_another_cut(cut_world: CutWorld) -> None:
    await cut_world.ready()
    _configure(cut_world, studio_final_cuts_in_flight_per_user=10)
    first = await cut_world.request()

    other_size = await cut_world.request(resolution=VideoResolution.RES_480P)
    await cut_world.add_take(cut_world.shot_ids[0])
    other_take = await cut_world.request()

    assert len({first.row.id, other_size.row.id, other_take.row.id}) == 3
    assert len({first.row.plan_hash, other_size.row.plan_hash, other_take.row.plan_hash}) == 3


async def test_final_cut_idempotency(cut_world: CutWorld) -> None:
    await cut_world.ready()
    for missing in ("", "   ", "k" * 129):
        with pytest.raises(IdempotencyKeyRequired):
            await cut_world.request(key=missing)
    first = await cut_world.request(key="same-key")
    charged = await cut_world.balance()

    replay = await cut_world.request(key="same-key")

    assert not replay.created
    assert replay.row.id == first.row.id
    with pytest.raises(IdempotencyConflict):
        await cut_world.request(key="same-key", resolution=VideoResolution.RES_480P)
    assert await cut_world.balance() == charged
    assert len(await cut_world.cuts()) == 1
    # A replay publishes nothing: one queued event, one balance change.
    assert len(cut_world.bus.balance_events) == 1
    async with cut_world.sessions()() as session:
        records = await session.scalars(
            select(StudioFinalCutRequest).where(
                StudioFinalCutRequest.user_id == cut_world.user_id,
                StudioFinalCutRequest.idempotency_key == "same-key",
            )
        )
        assert [record.final_cut_id for record in records] == [first.row.id]

    async with cut_world.sessions()() as session, session.begin():
        await session.execute(
            text(
                "UPDATE studio_final_cuts SET status = 'failed', "
                "error_code = 'internal_error', completed_at = now() WHERE id = :id"
            ),
            {"id": first.row.id},
        )
    await cut_world.delete_cut(first.row.id)

    async with cut_world.sessions()() as session:
        assert (
            await session.scalar(
                select(StudioFinalCutRequest.id).where(
                    StudioFinalCutRequest.user_id == cut_world.user_id,
                    StudioFinalCutRequest.idempotency_key == "same-key",
                )
            )
            is None
        )


async def test_a_deduplicated_key_replays_its_cut_after_a_repick(cut_world: CutWorld) -> None:
    await cut_world.ready()
    first = await cut_world.request(key="key-a")
    charged = await cut_world.balance()

    deduplicated = await cut_world.request(key="key-b")
    assert not deduplicated.created
    assert deduplicated.row.id == first.row.id
    await cut_world.add_take(cut_world.shot_ids[0])

    replay = await cut_world.request(key="key-b")

    assert not replay.created
    assert replay.row.id == first.row.id
    assert await cut_world.balance() == charged
    assert len(await cut_world.cuts()) == 1


async def test_a_deduplicated_key_conflicts_on_another_body(cut_world: CutWorld) -> None:
    await cut_world.ready()
    first = await cut_world.request(key="key-a")
    charged = await cut_world.balance()
    deduplicated = await cut_world.request(key="key-b")
    assert deduplicated.row.id == first.row.id

    with pytest.raises(IdempotencyConflict):
        await cut_world.request(key="key-b", resolution=VideoResolution.RES_480P)

    assert await cut_world.balance() == charged
    assert len(await cut_world.cuts()) == 1


async def test_concurrent_requests_with_one_new_key_record_it_once(
    cut_world: CutWorld, db_engine: AsyncEngine
) -> None:
    await cut_world.ready()
    original = await cut_world.request(key="original-key")
    charged = await cut_world.balance()
    pids: asyncio.Queue[int] = asyncio.Queue()

    async def competing_request() -> FinalCutWrite:
        async with cut_world.sessions()() as session:
            await pids.put(await backend_pid(session))
            service = cut_world.service(session)
            write = await service.request(
                cut_world.storyboard_id,
                FinalCutCreate(expected_tokens=1),
                idempotency_key="concurrent-key",
                user_id=cut_world.user_id,
                product_id=PRODUCT,
            )
            await session.commit()
            await service.publish(write)
            return write

    async with cut_world.sessions()() as session:
        service = cut_world.service(session)
        winner = await service.request(
            cut_world.storyboard_id,
            FinalCutCreate(expected_tokens=1),
            idempotency_key="concurrent-key",
            user_id=cut_world.user_id,
            product_id=PRODUCT,
        )
        competing = asyncio.create_task(competing_request())
        await wait_until_blocked(db_engine, await pids.get())
        await session.commit()
        await service.publish(winner)
    loser = await competing

    assert not winner.created and not loser.created
    assert winner.row.id == loser.row.id == original.row.id
    assert await cut_world.balance() == charged
    async with cut_world.sessions()() as session:
        records = await session.scalars(
            select(StudioFinalCutRequest).where(
                StudioFinalCutRequest.user_id == cut_world.user_id,
                StudioFinalCutRequest.idempotency_key == "concurrent-key",
            )
        )
        assert [record.final_cut_id for record in records] == [original.row.id]


# -- caps ------------------------------------------------------------------------------------------


async def _race(
    first_world: CutWorld, second_world: CutWorld, engine: AsyncEngine, **second: Any
) -> Any:
    """Run ``second_world``'s request while ``first_world``'s is uncommitted and holds the locks."""
    pids: asyncio.Queue[int] = asyncio.Queue()

    async def _request(world: CutWorld, session: AsyncSession, **kwargs: Any) -> FinalCutWrite:
        return await world.service(session).request(
            kwargs.get("storyboard_id", world.storyboard_id),
            FinalCutCreate(resolution=kwargs.get("resolution"), expected_tokens=1),
            idempotency_key=f"race-{uuid4().hex}",
            user_id=world.user_id,
            product_id=PRODUCT,
        )

    async def _second() -> FinalCutWrite:
        async with second_world.sessions()() as session:
            await pids.put(await backend_pid(session))
            write = await _request(second_world, session, **second)
            await session.commit()
            return write

    task: asyncio.Task[FinalCutWrite] | None = None
    results: Sequence[FinalCutWrite | BaseException] = []
    try:
        async with first_world.sessions()() as session:
            await _request(first_world, session)
            task = asyncio.create_task(_second())
            await wait_until_blocked(engine, await pids.get())
            await session.commit()
    finally:
        if task is not None:
            results = await asyncio.gather(task, return_exceptions=True)
    return results[0]


async def test_the_in_flight_limit_holds_under_concurrency(
    cut_world: CutWorld, db_engine: AsyncEngine
) -> None:
    other = await cut_world.sibling()  # another track: only the user's lock can serialise them
    await cut_world.ready()
    await other.ready()
    for world in (cut_world, other):
        _configure(world, studio_final_cuts_in_flight_per_user=1)

    result = await _race(cut_world, other, db_engine)

    assert isinstance(result, FinalCutQueueFull), result
    assert len(await cut_world.cuts()) == 1


async def test_the_per_audio_limit_holds_under_concurrency(
    cut_world: CutWorld, db_engine: AsyncEngine
) -> None:
    await cut_world.ready()
    _configure(cut_world, studio_final_cuts_per_audio=1, studio_final_cuts_in_flight_per_user=10)

    result = await _race(cut_world, cut_world, db_engine, resolution=VideoResolution.RES_480P)

    assert isinstance(result, FinalCutLimit), result
    assert result.detail == {"limit": 1}
    assert [cut.status for cut in await cut_world.cuts()] == [StudioFinalCutStatus.QUEUED.value]


async def test_a_finished_cut_does_not_count_as_in_flight(cut_world: CutWorld) -> None:
    await cut_world.ready()
    _configure(cut_world, studio_final_cuts_in_flight_per_user=1)
    first = await cut_world.request()
    with pytest.raises(FinalCutQueueFull):
        await cut_world.request(resolution=VideoResolution.RES_480P)
    async with cut_world.sessions()() as session, session.begin():
        await session.execute(
            text(
                "UPDATE studio_final_cuts SET status = 'failed', error_code = 'internal_error', "
                "completed_at = now() WHERE id = :id"
            ),
            {"id": first.row.id},
        )

    second = await cut_world.request(resolution=VideoResolution.RES_480P)

    assert second.created


async def test_a_storyboard_of_another_version_can_be_cut(cut_world: CutWorld) -> None:
    await cut_world.ready()
    board = await cut_world.takes.new_storyboard(
        _retitled(cut_world.takes.document, "Another harbour")
    )

    write = await cut_world.request(storyboard_id=board)

    assert write.row.storyboard_id == board
    assert [entry["shot_id"] for entry in write.row.plan] == [str(s) for s in cut_world.shot_ids]
