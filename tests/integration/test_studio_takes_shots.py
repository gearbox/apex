"""Reading shots, fingerprint carry-over, picks, library visibility and deleting takes (S4b)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from msgspec.structs import replace
from sqlalchemy import delete, event, select, update

from src.api.services.library import LibraryService
from src.api.services.library_holds import AssetHeldError, AssetHolder
from src.core.enums import AssetDeleteOutcome, JobStatus, MediaKind, VideoResolution
from src.core.library_ref import AssetRef, LibraryAssetSource
from src.db.models.library import LibraryAssetHold
from src.db.models.storage import GenerationJob, GenerationOutput
from src.db.models.studio import SHOT_PICK_HOLDER_KIND, StudioShotPick, StudioShotTake
from src.db.repositories.library import LibraryRepository
from src.db.repositories.output import OutputRepository
from src.studio.errors import (
    AudioVersionNotFound,
    TakeExpired,
    TakeInProgress,
    TakeIsPicked,
    TakeNotFound,
    TakeNotReady,
    TakesInProgress,
)
from src.studio.services.track import TrackService
from tests.library_holds_support import make_holds
from tests.studio_takes_support import PRODUCT, TakeWorld
from tests.track_audio_support import audio_service

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

    from src.api.schemas.studio_takes import ShotOut, ShotsOut
    from src.studio.storyboard import StoryboardDocument

pytestmark = pytest.mark.asyncio


async def _shots(world: TakeWorld, storyboard_id: UUID | None = None) -> dict[UUID, ShotOut]:
    async with world.sessions()() as session:
        out: ShotsOut = await world.service(session).shots(
            storyboard_id or world.storyboard_id, world.user_id, PRODUCT
        )
    return {shot.shot_id: shot for shot in out.shots}


async def _pick(world: TakeWorld, shot_id: UUID, take_id: UUID | None) -> None:
    async with world.sessions()() as session:
        await world.service(session).pick(world.audio_id, shot_id, take_id, world.user_id, PRODUCT)
        await session.commit()


async def _holds(world: TakeWorld) -> list[LibraryAssetHold]:
    async with world.sessions()() as session:
        rows = await session.execute(
            select(LibraryAssetHold)
            .where(
                LibraryAssetHold.user_id == world.user_id,
                LibraryAssetHold.holder_kind == SHOT_PICK_HOLDER_KIND,
            )
            .execution_options(populate_existing=True)
        )
        return list(rows.scalars().all())


# -- the shots list and the fingerprint carry-over ---------------------------------------------


async def test_every_shot_is_listed_in_document_order_with_its_takes(take_world: TakeWorld) -> None:
    first, _ = await take_world.take(take_world.shot_ids[0])
    queued, _ = await take_world.take(take_world.shot_ids[0], status="queued", job_status=None)
    shots = await _shots(take_world)
    assert list(shots) == take_world.shot_ids
    zero = shots[take_world.shot_ids[0]]
    assert {take.id for take in zero.takes} == {first.id, queued.id}
    by_id = {take.id: take for take in zero.takes}
    assert by_id[first.id].status.value == "submitted"
    assert by_id[first.id].job_status == "completed"
    assert by_id[first.id].usable is True
    output = by_id[first.id].output
    assert output is not None
    assert output.content_url.startswith("/v1/content/outputs/")
    assert by_id[queued.id].status.value == "queued"
    assert by_id[queued.id].job_status is None
    assert by_id[queued.id].usable is False
    assert shots[take_world.shot_ids[1]].takes == []
    assert [shot.duration_ms for shot in shots.values()] == [4_000, 6_000, 25_000, 25_000]


async def test_a_listed_take_is_never_the_jobs_status_copied(take_world: TakeWorld) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0], job_status=JobStatus.RUNNING)
    shot = (await _shots(take_world))[take_world.shot_ids[0]]
    assert shot.takes[0].status.value == "submitted"
    assert shot.takes[0].job_status == "running"
    async with take_world.sessions()() as session:
        await session.execute(
            update(GenerationJob)
            .where(GenerationJob.id == take.job_id)
            .values(status=JobStatus.FAILED.value)
        )
        await session.commit()
    shot = (await _shots(take_world))[take_world.shot_ids[0]]
    assert (shot.takes[0].status.value, shot.takes[0].job_status) == ("submitted", "failed")


async def test_takes_carry_over_to_a_storyboard_that_keeps_their_shots(
    take_world: TakeWorld,
) -> None:
    for shot_id in take_world.shot_ids:
        await take_world.take(shot_id)
    edited: StoryboardDocument = take_world.edited(
        take_world.shot_ids[1], description="Another wording entirely."
    )
    v2 = await take_world.new_storyboard(edited)

    shots = await _shots(take_world, v2)

    kept = shots[take_world.shot_ids[0]].takes[0]
    changed = shots[take_world.shot_ids[1]].takes[0]
    assert (kept.usable, kept.stale) == (True, False)
    assert (changed.usable, changed.stale) == (False, True)
    # The v1 storyboard still sees the old take as current.
    v1 = (await _shots(take_world))[take_world.shot_ids[1]].takes[0]
    assert (v1.usable, v1.stale) == (True, False)

    async with take_world.sessions()() as session:
        quote = await take_world.service(session).quote(
            v2,
            scope="missing",
            shot_ids=(),
            resolution=VideoResolution.RES_720P,
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )
    assert [item.shot_id for item in quote.takes] == [take_world.shot_ids[1]]


async def test_a_retimed_shot_keeps_a_take_that_is_still_long_enough(
    take_world: TakeWorld,
) -> None:
    for shot_id in take_world.shot_ids:
        await take_world.take(shot_id)
    first, second, third = (take_world.shot(i) for i in take_world.shot_ids[:3])
    document = take_world.document
    retimed = replace(
        document,
        scenes=(
            replace(
                document.scenes[0],
                shots=(
                    replace(first, end_ms=5_000),  # 5 s: longer than its 4 s take
                    replace(second, start_ms=5_000),  # 5 s: shorter than its 6 s take
                ),
            ),
            replace(
                document.scenes[1],
                shots=(replace(third, end_ms=30_000), document.scenes[1].shots[1]),  # 20 s < 25 s
            ),
        ),
    )
    v2 = await take_world.new_storyboard(retimed)

    shots = await _shots(take_world, v2)

    assert shots[first.id].takes[0].usable is False  # clip shorter than the shot
    assert shots[first.id].takes[0].stale is False  # but it is still the same picture
    assert shots[second.id].takes[0].usable is True
    assert shots[third.id].takes[0].usable is True


async def test_missing_covers_queued_and_running_takes_but_not_failed_or_expired_ones(
    take_world: TakeWorld,
) -> None:
    a, b, c, d = take_world.shot_ids
    await take_world.take(a, status="queued", job_status=None)
    await take_world.take(b, job_status=JobStatus.RUNNING)
    await take_world.take(c, status="failed")
    await take_world.take(d, output_expired=True)
    async with take_world.sessions()() as session:
        quote = await take_world.service(session).quote(
            take_world.storyboard_id,
            scope="missing",
            shot_ids=(),
            resolution=VideoResolution.RES_720P,
            user_id=take_world.user_id,
            product_id=PRODUCT,
        )
    assert [item.shot_id for item in quote.takes] == [c, d]


async def test_an_expired_take_shows_as_expired_and_is_not_usable(take_world: TakeWorld) -> None:
    await take_world.take(take_world.shot_ids[0], output_expired=True)
    take = (await _shots(take_world))[take_world.shot_ids[0]].takes[0]
    assert (take.expired, take.usable, take.output) == (True, False, None)


async def test_a_take_whose_job_was_deleted_reads_as_expired(take_world: TakeWorld) -> None:
    row, _ = await take_world.take(take_world.shot_ids[0])
    async with take_world.sessions()() as session:
        await session.execute(
            update(GenerationJob).where(GenerationJob.id == row.job_id).values(is_deleted=True)
        )
        await session.commit()
    take = (await _shots(take_world))[take_world.shot_ids[0]].takes[0]
    assert (take.expired, take.usable) == (True, False)


async def test_reading_the_shots_costs_one_statement_for_takes_and_one_for_picks(
    take_world: TakeWorld, db_engine: AsyncEngine
) -> None:
    completed, _ = await take_world.take(take_world.shot_ids[0])
    for shot_id in take_world.shot_ids:
        await take_world.take(shot_id)
        await take_world.take(shot_id, status="queued", job_status=None)
    await _pick(take_world, take_world.shot_ids[0], completed.id)
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_: object) -> None:
        statements.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", record)
    try:
        await _shots(take_world)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", record)

    reading_takes = [s for s in statements if "FROM studio_shot_takes" in s]
    reading_picks = [s for s in statements if "FROM studio_shot_picks" in s]
    assert len(reading_takes) == 1
    assert "generation_jobs" in reading_takes[0]
    assert "generation_outputs" in reading_takes[0]
    assert len(reading_picks) == 1


# -- picks -------------------------------------------------------------------------------------


async def test_a_pick_holds_the_takes_file_and_a_repick_moves_the_hold(
    take_world: TakeWorld,
) -> None:
    shot = take_world.shot_ids[0]
    first, first_output = await take_world.take(shot)
    second, second_output = await take_world.take(shot)
    assert first_output is not None
    assert second_output is not None

    await _pick(take_world, shot, first.id)
    holds = await _holds(take_world)
    assert [(h.holder_kind, h.output_id) for h in holds] == [
        (SHOT_PICK_HOLDER_KIND, first_output.id)
    ]
    assert (await _shots(take_world))[shot].pick is not None

    await _pick(take_world, shot, second.id)
    holds = await _holds(take_world)
    assert [h.output_id for h in holds] == [second_output.id]  # the old hold is gone, not kept
    pick = (await _shots(take_world))[shot].pick
    assert pick is not None
    assert pick.take_id == second.id
    assert pick.usable is True

    await _pick(take_world, shot, None)
    assert await _holds(take_world) == []
    assert (await _shots(take_world))[shot].pick is None
    async with take_world.sessions()() as session:
        picks = (await session.execute(select(StudioShotPick))).scalars().all()
    assert picks == []


async def test_picking_the_same_take_again_changes_nothing(take_world: TakeWorld) -> None:
    shot = take_world.shot_ids[0]
    take, _ = await take_world.take(shot)
    await _pick(take_world, shot, take.id)
    before = await _holds(take_world)
    await _pick(take_world, shot, take.id)
    assert [h.id for h in await _holds(take_world)] == [h.id for h in before]


async def test_unpicking_a_shot_without_a_pick_is_a_no_op(take_world: TakeWorld) -> None:
    await _pick(take_world, take_world.shot_ids[0], None)
    assert await _holds(take_world) == []


async def test_a_picked_file_survives_retention_and_an_unpicked_one_does_not(
    take_world: TakeWorld,
) -> None:
    shot = take_world.shot_ids[0]
    picked, picked_output = await take_world.take(shot)
    _, loose_output = await take_world.take(shot)
    assert picked_output is not None
    assert loose_output is not None
    await _pick(take_world, shot, picked.id)
    async with take_world.sessions()() as session:
        past = datetime.now(UTC) - timedelta(days=1)
        await session.execute(
            update(GenerationOutput)
            .where(GenerationOutput.id.in_([picked_output.id, loose_output.id]))
            .values(expires_at=past)
        )
        await session.commit()

    async with take_world.sessions()() as session:
        sweepable = await OutputRepository(session).get_expired()
        assert {output.id for output in sweepable} == {loose_output.id}
        await session.rollback()


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"status": "queued", "job_status": None}, TakeNotReady),
        ({"status": "failed"}, TakeNotReady),
        ({"job_status": JobStatus.RUNNING, "with_output": False}, TakeNotReady),
        ({"job_status": JobStatus.FAILED, "with_output": False}, TakeNotReady),
        ({"output_expired": True}, TakeExpired),
        ({"with_output": False}, TakeExpired),
    ],
)
async def test_a_take_that_is_not_ready_or_has_expired_cannot_be_picked(
    take_world: TakeWorld, kwargs: dict[str, object], error: type[Exception]
) -> None:
    shot = take_world.shot_ids[0]
    take, _ = await take_world.take(shot, **kwargs)  # type: ignore[arg-type]
    with pytest.raises(error):
        await _pick(take_world, shot, take.id)
    assert await _holds(take_world) == []


async def test_a_take_of_another_shot_or_audio_is_not_found(take_world: TakeWorld) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0])
    with pytest.raises(TakeNotFound):
        await _pick(take_world, take_world.shot_ids[1], take.id)
    with pytest.raises(TakeNotFound):
        await _pick(take_world, take_world.shot_ids[0], uuid4())


async def test_another_users_audio_cannot_be_picked_on(take_world: TakeWorld) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0])
    stranger = await take_world.hold.user()
    async with take_world.sessions()() as session:
        with pytest.raises(AudioVersionNotFound):
            await take_world.service(session).pick(
                take_world.audio_id, take_world.shot_ids[0], take.id, stranger.id, PRODUCT
            )


async def test_picking_does_not_need_the_take_to_fit_this_storyboard(
    take_world: TakeWorld,
) -> None:
    """Picks are per shot: a stale take can be picked; the assembly checks the storyboard."""
    shot = take_world.shot_ids[1]
    take, _ = await take_world.take(shot)
    v2 = await take_world.new_storyboard(
        take_world.edited(shot, description="Rewritten so the take is stale.")
    )
    assert (await _shots(take_world, v2))[shot].takes[0].stale is True
    await _pick(take_world, shot, take.id)
    pick = (await _shots(take_world, v2))[shot].pick
    assert pick is not None
    assert pick.usable is False  # reported against this storyboard, not refused


# -- deleting an audio version or a track with takes ---------------------------------------------


@pytest.mark.parametrize("what", ["audio", "track"])
async def test_deleting_the_audio_or_the_track_removes_takes_and_picks_and_releases_their_holds(
    take_world: TakeWorld, what: str
) -> None:
    shot = take_world.shot_ids[0]
    take, _ = await take_world.take(shot)
    await take_world.take(shot)
    await _pick(take_world, shot, take.id)
    assert len(await _holds(take_world)) == 1
    before = await take_world.hold.hold_count()

    async with take_world.sessions()() as session:
        if what == "audio":
            await audio_service(session).delete(take_world.audio_id, take_world.user_id, PRODUCT)
        else:
            await TrackService(session, make_holds(session)).delete(
                take_world.track_id, take_world.user_id, PRODUCT
            )
        await session.commit()

    async with take_world.sessions()() as session:
        assert (await session.execute(select(StudioShotTake))).scalars().all() == []
        assert (await session.execute(select(StudioShotPick))).scalars().all() == []
    assert await _holds(take_world) == []
    # The audio's own hold and the pick's hold are both gone, in the same transaction.
    assert await take_world.hold.hold_count() == before - 2


@pytest.mark.parametrize("what", ["audio", "track"])
@pytest.mark.parametrize(
    "in_flight",
    [
        {"status": "queued", "job_status": None},
        {"job_status": JobStatus.QUEUED, "with_output": False},
        {"job_status": JobStatus.RUNNING, "with_output": False},
    ],
)
async def test_a_take_in_flight_blocks_deleting_the_audio_or_the_track(
    take_world: TakeWorld, what: str, in_flight: dict[str, object]
) -> None:
    await take_world.take(take_world.shot_ids[0], **in_flight)  # type: ignore[arg-type]

    async def attempt() -> None:
        async with take_world.sessions()() as session:
            if what == "audio":
                await audio_service(session).delete(
                    take_world.audio_id, take_world.user_id, PRODUCT
                )
            else:
                await TrackService(session, make_holds(session)).delete(
                    take_world.track_id, take_world.user_id, PRODUCT
                )
            await session.commit()

    with pytest.raises(TakesInProgress):
        await attempt()
    async with take_world.sessions()() as session:
        assert len((await session.execute(select(StudioShotTake))).scalars().all()) == 1

    # Once the job is terminal the delete is allowed.
    async with take_world.sessions()() as session:
        await session.execute(
            update(StudioShotTake)
            .where(StudioShotTake.user_id == take_world.user_id)
            .values(status="failed", error_code="internal_error", job_id=None)
        )
        await session.commit()
    await attempt()
    async with take_world.sessions()() as session:
        assert (await session.execute(select(StudioShotTake))).scalars().all() == []


# -- library visibility ---------------------------------------------------------------------------


async def test_a_takes_output_is_hidden_from_the_library_until_the_user_shows_it(
    take_world: TakeWorld,
) -> None:
    take, output = await take_world.take(take_world.shot_ids[0])
    assert output is not None

    async def listed() -> set[UUID]:
        async with take_world.sessions()() as session:
            rows = await LibraryRepository(session).list_assets(
                take_world.user_id, PRODUCT, limit=50
            )
            return {row.id for row in rows}

    async def patch(value: bool) -> bool:
        async with take_world.sessions()() as session:
            out = await take_world.service(session).set_in_library(
                take.id, value, take_world.user_id, PRODUCT
            )
            await session.commit()
            return out.in_library

    async def readable() -> bool:
        async with take_world.sessions()() as session:
            return (
                await OutputRepository(session).get(output.id, user_id=take_world.user_id)
            ) is not None

    assert output.id not in await listed()
    assert await readable()
    assert await patch(True) is True
    assert output.id in await listed()
    assert await readable()
    assert await patch(False) is False
    assert output.id not in await listed()
    assert await readable()


async def test_a_take_without_a_job_cannot_be_shown_in_the_library(take_world: TakeWorld) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0], status="queued", job_status=None)
    async with take_world.sessions()() as session:
        with pytest.raises(TakeNotReady):
            await take_world.service(session).set_in_library(
                take.id, True, take_world.user_id, PRODUCT
            )


# -- deleting a take --------------------------------------------------------------------------------


async def test_a_picked_take_cannot_be_deleted(take_world: TakeWorld) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0])
    await _pick(take_world, take_world.shot_ids[0], take.id)
    async with take_world.sessions()() as session:
        with pytest.raises(TakeIsPicked):
            await take_world.service(session).delete(take.id, take_world.user_id, PRODUCT)


@pytest.mark.parametrize(
    "in_flight",
    [
        {"status": "queued", "job_status": None},
        {"job_status": JobStatus.RUNNING, "with_output": False},
    ],
)
async def test_a_take_in_flight_cannot_be_deleted(
    take_world: TakeWorld, in_flight: dict[str, object]
) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0], **in_flight)  # type: ignore[arg-type]
    async with take_world.sessions()() as session:
        with pytest.raises(TakeInProgress):
            await take_world.service(session).delete(take.id, take_world.user_id, PRODUCT)


async def test_deleting_a_take_deletes_its_output_through_the_library_and_the_row(
    take_world: TakeWorld,
) -> None:
    take, output = await take_world.take(take_world.shot_ids[0])
    assert output is not None
    async with take_world.sessions()() as session:
        await take_world.service(session).delete(take.id, take_world.user_id, PRODUCT)
    assert not await take_world.hold.output_exists(output)
    async with take_world.sessions()() as session:
        assert (await session.execute(select(StudioShotTake))).scalars().all() == []
    # The library's own delete: the database first, then the object in R2.
    take_world.storage.delete.assert_awaited_once_with(output.storage_key)
    async with take_world.sessions()() as session:
        remaining = await session.scalar(
            select(GenerationOutput.id).where(GenerationOutput.id == output.id)
        )
    assert remaining is None


async def test_deleting_a_failed_take_is_just_its_row(take_world: TakeWorld) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0], status="failed")
    async with take_world.sessions()() as session:
        await take_world.service(session).delete(take.id, take_world.user_id, PRODUCT)
        await session.commit()
    async with take_world.sessions()() as session:
        assert (await session.execute(select(StudioShotTake))).scalars().all() == []
    take_world.storage.delete.assert_not_awaited()


async def test_a_take_whose_output_is_already_gone_deletes_as_a_row(take_world: TakeWorld) -> None:
    take, output = await take_world.take(take_world.shot_ids[0])
    assert output is not None
    async with take_world.sessions()() as session:
        await session.execute(delete(GenerationOutput).where(GenerationOutput.id == output.id))
        await session.commit()
    async with take_world.sessions()() as session:
        await take_world.service(session).delete(take.id, take_world.user_id, PRODUCT)
        await session.commit()
    async with take_world.sessions()() as session:
        assert (await session.execute(select(StudioShotTake))).scalars().all() == []


async def test_a_delete_that_finds_the_output_gone_at_the_library_still_removes_the_row(
    take_world: TakeWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The video vanished between our read and the library's delete (retention): NOT_FOUND."""
    take, _ = await take_world.take(take_world.shot_ids[0])

    async def vanished(
        self: LibraryService,  # noqa: ARG001
        *_: object,
        session: AsyncSession,
        **__: object,
    ) -> AssetDeleteOutcome:
        await session.rollback()  # what the real method does before reporting NOT_FOUND
        return AssetDeleteOutcome.NOT_FOUND

    monkeypatch.setattr(LibraryService, "delete_asset", vanished)
    async with take_world.sessions()() as session:
        await take_world.service(session).delete(take.id, take_world.user_id, PRODUCT)
    async with take_world.sessions()() as session:
        assert (await session.execute(select(StudioShotTake))).scalars().all() == []


async def test_a_take_whose_video_something_else_holds_is_not_deleted(
    take_world: TakeWorld,
) -> None:
    take, output = await take_world.take(take_world.shot_ids[0])
    assert output is not None
    async with take_world.sessions()() as session:
        await make_holds(session).hold(
            AssetRef(source=LibraryAssetSource.OUTPUT, asset_id=output.id),
            holder=AssetHolder(kind="test.other", id=uuid4()),
            user_id=take_world.user_id,
            product_id=PRODUCT,
            accept=frozenset({MediaKind.VIDEO}),
        )
        await session.commit()
    async with take_world.sessions()() as session:
        with pytest.raises(AssetHeldError):
            await take_world.service(session).delete(take.id, take_world.user_id, PRODUCT)
    async with take_world.sessions()() as session:
        assert len((await session.execute(select(StudioShotTake))).scalars().all()) == 1
    assert await take_world.hold.output_exists(output)


async def test_a_take_of_another_user_is_not_found_when_deleted_or_read(
    take_world: TakeWorld,
) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0])
    stranger = await take_world.hold.user()
    async with take_world.sessions()() as session:
        service = take_world.service(session)
        with pytest.raises(TakeNotFound):
            await service.get(take.id, stranger.id, PRODUCT)
        with pytest.raises(TakeNotFound):
            await service.delete(take.id, stranger.id, PRODUCT)
        with pytest.raises(TakeNotFound):
            await service.set_in_library(take.id, True, stranger.id, PRODUCT)
        with pytest.raises(TakeNotFound):
            await service.get(take.id, take_world.user_id, "synthara")


async def test_a_take_detail_carries_its_prompt(take_world: TakeWorld) -> None:
    take, _ = await take_world.take(take_world.shot_ids[0])
    async with take_world.sessions()() as session:
        detail = await take_world.service(session).get(take.id, take_world.user_id, PRODUCT)
    assert detail.prompt == "A prompt."
    assert detail.audio_version_id == take_world.audio_id
    assert detail.fingerprint == take_world.fingerprint(take_world.shot_ids[0])
