"""C10: the sweeps that keep the queue moving while no analyzer is up, against PostgreSQL."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from src.core.enums import AudioAnalysisJobKind
from src.db.repositories.audio_analysis_jobs import AudioAnalysisJobRepository

if TYPE_CHECKING:
    from uuid import UUID

    from tests.audio_analysis_support import AnalysisWorld

LEASE_SECONDS = 600


async def _queued(world: AnalysisWorld, count: int = 1) -> list[UUID]:
    first = await world.song()
    songs = [first, *[await world.song(first.user) for _ in range(count - 1)]]
    return [(await world.request(song, active=100, hourly=100)).row.id for song in songs]


async def _claim(world: AnalysisWorld) -> UUID:
    """Claim the oldest queued job the way the analyzer does (committed)."""
    async with world.factory() as session:
        job = await AudioAnalysisJobRepository(session).claim_next(
            kind=AudioAnalysisJobKind.MUSICAL, lease_seconds=LEASE_SECONDS
        )
        await session.commit()
    assert job is not None
    return job.id


async def _expire_lease(world: AnalysisWorld, job_id: UUID) -> None:
    await world.sql(
        "UPDATE audio_analysis_jobs SET lease_expires_at = now() - interval '1 minute' "
        "WHERE id = :id",
        id=job_id,
    )


async def _age_in_queue(world: AnalysisWorld, job_id: UUID, *, minutes: int) -> None:
    await world.sql(
        "UPDATE audio_analysis_jobs SET updated_at = now() - make_interval(mins => :minutes) "
        "WHERE id = :id",
        id=job_id,
        minutes=minutes,
    )


def _statuses(world: AnalysisWorld, job_id: UUID) -> list[tuple[str, str | None]]:
    return [(p.status, p.error_code) for p in world.events_of(job_id)]


class TestExpiredLeases:
    async def test_an_expired_lease_queues_the_job_again_once_then_fails_it(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        (job_id,) = await _queued(world)
        sweeper = world.sweeper(max_attempts=2)

        await _claim(world)
        await _expire_lease(world, job_id)
        assert await sweeper.sweep() == 1

        requeued = await world.job(job_id)
        assert requeued is not None
        assert (requeued.status, requeued.attempts) == ("queued", 1)
        assert (requeued.lease_token, requeued.lease_expires_at) == (None, None)
        assert requeued.error_code is None

        # The second claim is the last one the maximum allows.
        await _claim(world)
        await _expire_lease(world, job_id)
        assert await sweeper.sweep() == 1

        failed = await world.job(job_id)
        assert failed is not None
        assert (failed.status, failed.error_code, failed.attempts) == (
            "failed",
            "attempts_exhausted",
            2,
        )
        assert failed.finished_at is not None
        assert (failed.lease_token, failed.lease_expires_at) == (None, None)
        # A finished job is left alone, and each change was published once.
        assert await sweeper.sweep() == 0
        assert _statuses(world, job_id) == [
            ("queued", None),  # the request
            ("queued", None),  # taken back
            ("failed", "attempts_exhausted"),
        ]

    async def test_a_job_that_may_not_try_again_fails_at_once(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        (job_id,) = await _queued(world)
        await _claim(world)
        await _expire_lease(world, job_id)

        assert await world.sweeper(max_attempts=1).sweep() == 1

        failed = await world.job(job_id)
        assert failed is not None
        assert (failed.status, failed.error_code) == ("failed", "attempts_exhausted")

    async def test_a_lease_that_is_still_valid_is_left_alone(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        (job_id,) = await _queued(world)
        await _claim(world)

        assert await world.sweeper().sweep() == 0

        running = await world.job(job_id)
        assert running is not None
        assert (running.status, running.attempts) == ("running", 1)
        assert _statuses(world, job_id) == [("queued", None)]

    async def test_a_job_taken_back_is_not_failed_for_its_age(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        (job_id,) = await _queued(world)
        await _claim(world)
        await _expire_lease(world, job_id)
        # Created long before the queue timeout, but it only just went back into the queue.
        await world.sql(
            "UPDATE audio_analysis_jobs SET created_at = now() - interval '1 day' WHERE id = :id",
            id=job_id,
        )

        assert await world.sweeper(queue_timeout_seconds=1800).sweep() == 1

        again = await world.job(job_id)
        assert again is not None
        assert again.status == "queued"

    async def test_a_recovered_job_runs_to_the_end(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        job_id = (await world.request(song)).row.id
        await _claim(world)  # the analyzer that took it died
        await _expire_lease(world, job_id)
        await world.sweeper().sweep()

        assert await world.runner().run_once() is True

        done = await world.job(job_id)
        assert done is not None
        assert (done.status, done.attempts) == ("succeeded", 2)


class TestStaleQueue:
    async def test_a_job_nothing_took_fails_as_analyzer_unavailable(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        stale, fresh = await _queued(world, 2)
        await _age_in_queue(world, stale, minutes=31)

        assert await world.sweeper(queue_timeout_seconds=1800).sweep() == 1

        failed = await world.job(stale)
        untouched = await world.job(fresh)
        assert failed is not None
        assert untouched is not None
        assert (failed.status, failed.error_code) == ("failed", "analyzer_unavailable")
        assert failed.finished_at is not None
        assert failed.attempts == 0
        assert untouched.status == "queued"
        assert _statuses(world, stale) == [("queued", None), ("failed", "analyzer_unavailable")]
        assert _statuses(world, fresh) == [("queued", None)]

    async def test_a_failed_stale_job_frees_its_asset(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        job_id = (await world.request(song)).row.id
        await _age_in_queue(world, job_id, minutes=31)
        await world.sweeper().sweep()

        again = await world.request(song)

        assert again.created is True
        assert again.row.id != job_id


class TestPublishing:
    async def test_every_change_is_published_after_its_commit(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        requeued, exhausted, stale = await _queued(world, 3)
        await _claim(world)
        await _claim(world)
        await _expire_lease(world, requeued)
        await _expire_lease(world, exhausted)
        await world.sql("UPDATE audio_analysis_jobs SET attempts = 2 WHERE id = :id", id=exhausted)
        await _age_in_queue(world, stale, minutes=31)
        seen: dict[UUID, str | None] = {}

        async def on_publish(_user: UUID, _kind: Any, payload: Any) -> None:
            row = await world.job(payload.job_id)
            seen[payload.job_id] = row.status if row else None

        world.bus.on_publish = on_publish
        published_before = len(world.bus.events)

        assert await world.sweeper(max_attempts=2).sweep() == 3

        assert len(world.bus.events) - published_before == 3
        # What a subscriber reads back when the event arrives is already the new state.
        assert seen == {requeued: "queued", exhausted: "failed", stale: "failed"}
        assert world.events_of(requeued)[-1].status == "queued"
        assert world.events_of(exhausted)[-1].error_code == "attempts_exhausted"
        assert world.events_of(stale)[-1].error_code == "analyzer_unavailable"

    async def test_a_sweep_with_nothing_to_do_publishes_nothing(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        await _queued(world)
        published = len(world.bus.events)

        assert await world.sweeper().sweep() == 0

        assert len(world.bus.events) == published

    async def test_a_failing_bus_does_not_undo_the_sweep(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        (job_id,) = await _queued(world)
        await _age_in_queue(world, job_id, minutes=31)

        async def refuse(*_args: Any) -> None:
            raise RuntimeError("the bus is down")

        world.bus.on_publish = refuse

        assert await world.sweeper().sweep() == 1

        failed = await world.job(job_id)
        assert failed is not None
        assert failed.status == "failed"


class TestConcurrentSweeps:
    async def test_a_sweep_skips_rows_another_sweep_holds(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        first, second = await _queued(world, 2)
        await _claim(world)
        await _claim(world)
        await _expire_lease(world, first)
        await _expire_lease(world, second)
        published = len(world.bus.events)

        # One sweep holds both rows (its transaction is open); a whole second sweep runs now.
        async with world.factory() as holder:
            held = await AudioAnalysisJobRepository(holder).requeue_or_fail_expired(max_attempts=2)
            skipped = await world.sweeper(max_attempts=2).sweep()
            await holder.commit()

        assert sorted(row.id for row in held.requeued) == sorted([first, second])
        assert skipped == 0
        assert len(world.bus.events) == published
        # The rows moved once; another sweep finds nothing left to change.
        assert await world.sweeper(max_attempts=2).sweep() == 0
        for job_id in (first, second):
            row = await world.job(job_id)
            assert row is not None
            assert row.status == "queued"

    async def test_two_sweeps_at_once_change_each_row_once(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        ids = await _queued(world, 4)
        for _ in ids:
            await _claim(world)
        for job_id in ids:
            await _expire_lease(world, job_id)
        published = len(world.bus.events)

        changed = await asyncio.gather(
            world.sweeper(max_attempts=2).sweep(), world.sweeper(max_attempts=2).sweep()
        )

        assert sum(changed) == 4
        assert len(world.bus.events) - published == 4
        for job_id in ids:
            assert _statuses(world, job_id) == [("queued", None), ("queued", None)]
            row = await world.job(job_id)
            assert row is not None
            assert (row.status, row.attempts) == ("queued", 1)
