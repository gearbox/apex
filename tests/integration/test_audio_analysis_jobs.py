"""C7, C13, C14: the job queue and the analysis cache, against PostgreSQL."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from src.core.audio_analysis import AudioAnalysis, AudioBeat
from src.core.enums import (
    AudioAnalysisErrorCode,
    AudioAnalysisJobKind,
    AudioAnalysisJobStatus,
    AudioAnalysisSource,
)
from src.core.library_ref import AssetRef, LibraryAssetSource
from src.db.integrity import violated_constraint
from src.db.models.library import AudioAnalysisJob, LibraryAudioAnalysis
from src.db.repositories.audio_analysis_jobs import (
    ACTIVE_JOB_INDEXES,
    AudioAnalysisJobRepository,
)
from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository

if TYPE_CHECKING:
    from uuid import UUID

    from tests.audio_analysis_support import AnalysisWorld, Song

MUSICAL = AudioAnalysisJobKind.MUSICAL
LEASE_SECONDS = 600

_JOB_CHECKS = frozenset(
    {
        "ck_audio_analysis_jobs_one_asset",
        "ck_audio_analysis_jobs_kind",
        "ck_audio_analysis_jobs_duration",
        "ck_audio_analysis_jobs_status",
        "ck_audio_analysis_jobs_error_code_value",
        "ck_audio_analysis_jobs_error_code",
        "ck_audio_analysis_jobs_attempts",
        "ck_audio_analysis_jobs_lease",
        "ck_audio_analysis_jobs_lease_pair",
    }
)


def _analysis(bpm: float = 120.0) -> AudioAnalysis:
    return AudioAnalysis(
        bpm=bpm,
        time_signature=4,
        key="C major",
        beats=(AudioBeat(t_ms=500, bar=1), AudioBeat(t_ms=1000, bar=2)),
        sections=(),
        dropped_beats=0,
        dropped_sections=0,
        partial=False,
    )


async def _queued_jobs(world: AnalysisWorld, count: int) -> list[UUID]:
    """``count`` queued jobs of one user (one audio version each), oldest first."""
    first = await world.song()
    songs = [first, *[await world.song(first.user) for _ in range(count - 1)]]
    ids: list[UUID] = []
    for song in songs:
        ids.append((await world.request(song, active=100, hourly=100)).row.id)
    return ids


class TestClaim:
    async def test_two_claimers_get_different_jobs(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        first_id, second_id = await _queued_jobs(world, 2)

        # The first claimer holds its row (uncommitted); the second one skips it, and is not
        # blocked behind it.
        async with world.factory() as one, world.factory() as other, world.factory() as third:
            taken = await AudioAnalysisJobRepository(one).claim_next(
                kind=MUSICAL, lease_seconds=LEASE_SECONDS
            )
            skipped = await AudioAnalysisJobRepository(other).claim_next(
                kind=MUSICAL, lease_seconds=LEASE_SECONDS
            )
            nothing = await AudioAnalysisJobRepository(third).claim_next(
                kind=MUSICAL, lease_seconds=LEASE_SECONDS
            )

        assert taken is not None
        assert skipped is not None
        assert (taken.id, skipped.id) == (first_id, second_id)
        assert nothing is None

    async def test_only_queued_jobs_are_claimed_oldest_first(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        oldest, finished, failed, newest = await _queued_jobs(world, 4)
        await world.sql(
            "UPDATE audio_analysis_jobs SET status = 'succeeded', finished_at = now() "
            "WHERE id = :id",
            id=finished,
        )
        await world.sql(
            "UPDATE audio_analysis_jobs SET status = 'failed', error_code = 'timeout', "
            "finished_at = now() WHERE id = :id",
            id=failed,
        )

        claimed: list[UUID | None] = []
        for _ in range(3):
            async with world.factory() as session:
                job = await AudioAnalysisJobRepository(session).claim_next(
                    kind=MUSICAL, lease_seconds=LEASE_SECONDS
                )
                await session.commit()
            claimed.append(job.id if job else None)

        assert claimed == [oldest, newest, None]

    async def test_a_claim_counts_the_attempt_and_leases_the_job(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        (job_id,) = await _queued_jobs(world, 1)

        async with world.factory() as session:
            job = await AudioAnalysisJobRepository(session).claim_next(
                kind=MUSICAL, lease_seconds=LEASE_SECONDS
            )
            await session.commit()

        assert job is not None
        assert job.id == job_id
        assert job.status == "running"
        assert job.attempts == 1
        assert job.lease_token is not None
        assert job.started_at is not None
        assert job.lease_expires_at is not None
        # Both are the statement's own ``now()``.
        assert job.lease_expires_at - job.started_at == timedelta(seconds=LEASE_SECONDS)
        stored = await world.job(job_id)
        assert stored is not None
        assert (stored.status, stored.attempts, stored.lease_token) == (
            "running",
            1,
            job.lease_token,
        )

    async def test_every_claim_writes_a_new_token(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        (job_id,) = await _queued_jobs(world, 1)

        async def claim() -> AudioAnalysisJob:
            async with world.factory() as session:
                job = await AudioAnalysisJobRepository(session).claim_next(
                    kind=MUSICAL, lease_seconds=LEASE_SECONDS
                )
                await session.commit()
            assert job is not None
            return job

        first = await claim()
        await world.sql(
            "UPDATE audio_analysis_jobs SET status = 'queued', lease_token = NULL, "
            "lease_expires_at = NULL WHERE id = :id",
            id=job_id,
        )
        second = await claim()

        assert (first.attempts, second.attempts) == (1, 2)
        assert first.lease_token != second.lease_token


class TestGuardedWrites:
    async def _claimed(self, world: AnalysisWorld) -> AudioAnalysisJob:
        await _queued_jobs(world, 1)
        async with world.factory() as session:
            job = await AudioAnalysisJobRepository(session).claim_next(
                kind=MUSICAL, lease_seconds=LEASE_SECONDS
            )
            await session.commit()
        assert job is not None
        return job

    async def test_complete_records_the_analysis_and_the_analyzer(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        job = await self._claimed(world)
        asset = _asset_of(job)
        assert job.lease_token is not None

        async with world.factory() as session:
            row, _ = await LibraryAudioAnalysisRepository(session).upsert(
                asset, AudioAnalysisSource.APEX, _analysis(), analyzer="fake/v1+key/kk-v1"
            )
            done = await AudioAnalysisJobRepository(session).complete(
                job.id, job.lease_token, analysis_id=row.id, analyzer="fake/v1+key/kk-v1"
            )
            await session.commit()

        assert done is not None
        assert done.status == "succeeded"
        assert done.analysis_id == row.id
        assert done.analyzer == "fake/v1+key/kk-v1"
        assert done.error_code is None
        assert done.lease_token is None
        assert done.lease_expires_at is None
        assert done.finished_at is not None

    async def test_a_lost_claim_writes_nothing(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        job = await self._claimed(world)
        stale_token = uuid4()

        async with world.factory() as session:
            repository = AudioAnalysisJobRepository(session)
            completed = await repository.complete(
                job.id, stale_token, analysis_id=uuid4(), analyzer="x"
            )
            failed = await repository.fail_running(
                job.id, stale_token, error_code=AudioAnalysisErrorCode.TIMEOUT
            )
            locked = await repository.lock_claimed(job.id, stale_token)
            await session.commit()

        assert (completed, failed, locked) == (None, None, None)
        stored = await world.job(job.id)
        assert stored is not None
        assert (stored.status, stored.lease_token) == ("running", job.lease_token)

    async def test_a_job_is_terminal_once(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        job = await self._claimed(world)
        assert job.lease_token is not None

        async with world.factory() as session:
            failed = await AudioAnalysisJobRepository(session).fail_running(
                job.id, job.lease_token, error_code=AudioAnalysisErrorCode.DECODE_FAILED
            )
            await session.commit()
        async with world.factory() as session:
            again = await AudioAnalysisJobRepository(session).fail_running(
                job.id, job.lease_token, error_code=AudioAnalysisErrorCode.TIMEOUT
            )
            completed = await AudioAnalysisJobRepository(session).complete(
                job.id, job.lease_token, analysis_id=uuid4(), analyzer="x"
            )
            await session.commit()

        assert failed is not None
        assert (failed.status, failed.error_code) == ("failed", "decode_failed")
        assert (again, completed) == (None, None)
        stored = await world.job(job.id)
        assert stored is not None
        assert (stored.status, stored.error_code) == ("failed", "decode_failed")


def _asset_of(job: AudioAnalysisJob) -> AssetRef:
    assert job.upload_id is not None
    return AssetRef(LibraryAssetSource.UPLOAD, job.upload_id)


class TestRequestQueries:
    async def test_hour_window_uses_the_database_clock(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        job = (await world.request(song)).row

        await world.sql(
            "UPDATE audio_analysis_jobs SET created_at = now() - interval '59 minutes' "
            "WHERE id = :id",
            id=job.id,
        )
        async with world.factory() as session:
            count = await AudioAnalysisJobRepository(session).count_created_within(
                timedelta(hours=1), user_id=song.user.id, product_id=song.user.product_id
            )
        assert count == 1

        await world.sql(
            "UPDATE audio_analysis_jobs SET created_at = now() - interval '61 minutes' "
            "WHERE id = :id",
            id=job.id,
        )
        async with world.factory() as session:
            count = await AudioAnalysisJobRepository(session).count_created_within(
                timedelta(hours=1), user_id=song.user.id, product_id=song.user.product_id
            )
        assert count == 0


class TestJobConstraints:
    """C14: the table refuses a row that contradicts itself."""

    async def _job(self, world: AnalysisWorld) -> UUID:
        (job_id,) = await _queued_jobs(world, 1)
        return job_id

    async def _refused(self, world: AnalysisWorld, statement: str, job_id: UUID) -> str | None:
        with pytest.raises(IntegrityError) as caught:
            # ``statement`` is one of this file's own parametrized literals, never input.
            await world.sql(
                f"UPDATE audio_analysis_jobs SET {statement} WHERE id = :id",  # noqa: S608
                id=job_id,
            )
        return violated_constraint(caught.value, _JOB_CHECKS)

    @pytest.mark.parametrize(
        ("assignment", "constraint"),
        [
            # failed <=> an error code
            ("status = 'failed'", "ck_audio_analysis_jobs_error_code"),
            ("error_code = 'timeout'", "ck_audio_analysis_jobs_error_code"),
            ("status = 'failed', error_code = 'boom'", "ck_audio_analysis_jobs_error_code_value"),
            # running <=> a lease token, and the token comes with its expiry
            ("status = 'running'", "ck_audio_analysis_jobs_lease"),
            (
                "lease_token = gen_random_uuid(), lease_expires_at = now()",
                "ck_audio_analysis_jobs_lease",
            ),
            (
                "status = 'running', lease_token = gen_random_uuid()",
                "ck_audio_analysis_jobs_lease_pair",
            ),
            ("kind = 'structure'", "ck_audio_analysis_jobs_kind"),
            ("status = 'paused'", "ck_audio_analysis_jobs_status"),
            ("attempts = -1", "ck_audio_analysis_jobs_attempts"),
            ("duration_ms = 0", "ck_audio_analysis_jobs_duration"),
            ("upload_id = NULL", "ck_audio_analysis_jobs_one_asset"),
        ],
    )
    async def test_the_table_refuses_a_contradicting_row(
        self, analysis_world: AnalysisWorld, assignment: str, constraint: str
    ) -> None:
        job_id = await self._job(analysis_world)

        assert await self._refused(analysis_world, assignment, job_id) == constraint

        stored = await analysis_world.job(job_id)
        assert stored is not None
        assert stored.status == "queued"

    async def test_a_second_active_job_of_one_asset_is_refused(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        first = (await world.request(song)).row

        async def insert_another() -> AudioAnalysisJob:
            async with world.factory() as session:
                job = await AudioAnalysisJobRepository(session).insert(
                    user_id=song.user.id,
                    product_id=song.user.product_id,
                    audio_version_id=song.audio_id,
                    asset=song.asset,
                    kind=MUSICAL,
                    duration_ms=6000,
                )
                await session.commit()
                return job

        with pytest.raises(IntegrityError) as caught:
            await insert_another()
        assert violated_constraint(caught.value, ACTIVE_JOB_INDEXES) == (
            "uq_audio_analysis_jobs_active_upload"
        )

        # Once the first job is over (any way it ends), the asset can be analyzed again.
        await world.sql(
            "UPDATE audio_analysis_jobs SET status = 'failed', error_code = 'timeout', "
            "finished_at = now() WHERE id = :id",
            id=first.id,
        )
        second = await insert_another()
        assert second.id != first.id
        assert second.status == AudioAnalysisJobStatus.QUEUED.value

    async def test_the_active_indexes_are_unique_and_partial(
        self, analysis_world: AnalysisWorld
    ) -> None:
        # The partial unique indexes exist for both asset columns, restricted to active jobs.
        async with analysis_world.factory() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes "
                        "WHERE tablename = 'audio_analysis_jobs' AND indexname LIKE 'uq_%'"
                    )
                )
            ).all()

        by_name: dict[str, str] = {name: definition for name, definition in rows}  # noqa: C416
        assert set(by_name) == set(ACTIVE_JOB_INDEXES)
        for definition in by_name.values():
            assert "UNIQUE" in definition
            assert "kind" in definition
            assert "status" in definition
            assert "queued" in definition
            assert "running" in definition


class TestAnalysisCache:
    """C13: what ``upsert`` does with the analyzer."""

    @staticmethod
    async def _xmin(world: AnalysisWorld, analysis_id: UUID) -> str:
        async with world.factory() as session:
            return str(
                (
                    await session.execute(
                        text("SELECT xmin::text FROM library_audio_analyses WHERE id = :id"),
                        {"id": analysis_id},
                    )
                ).scalar_one()
            )

    async def _stored(self, world: AnalysisWorld, song: Song) -> list[LibraryAudioAnalysis]:
        async with world.factory() as session:
            return list(
                (
                    await session.execute(
                        select(LibraryAudioAnalysis).where(
                            LibraryAudioAnalysis.upload_id == song.upload.id
                        )
                    )
                )
                .scalars()
                .all()
            )

    async def _upsert(
        self,
        world: AnalysisWorld,
        song: Song,
        analysis: AudioAnalysis,
        *,
        analyzer: str | None,
        source: AudioAnalysisSource = AudioAnalysisSource.APEX,
    ) -> tuple[LibraryAudioAnalysis, bool]:
        async with world.factory() as session:
            result = await LibraryAudioAnalysisRepository(session).upsert(
                song.asset, source, analysis, analyzer=analyzer
            )
            await session.commit()
            return result

    async def test_an_identical_write_leaves_the_row_untouched(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        created, inserted = await self._upsert(world, song, _analysis(), analyzer="a/v1")
        before = await self._xmin(world, created.id)

        again, inserted_again = await self._upsert(world, song, _analysis(), analyzer="a/v1")

        assert (inserted, inserted_again) == (True, False)
        assert again.id == created.id
        assert again.created_at == created.created_at
        assert await self._xmin(world, created.id) == before

    async def test_another_analyzer_replaces_the_row_in_place(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        created, _ = await self._upsert(world, song, _analysis(), analyzer="a/v1")
        await world.sql(
            "UPDATE library_audio_analyses SET created_at = now() - interval '30 days' "
            "WHERE id = :id",
            id=created.id,
        )
        async with world.factory() as session:
            aged = await session.get(LibraryAudioAnalysis, created.id, populate_existing=True)
        assert aged is not None
        before = await self._xmin(world, created.id)

        replaced, inserted = await self._upsert(world, song, _analysis(), analyzer="a/v2")

        assert inserted is False
        assert replaced.id == created.id
        assert replaced.analyzer == "a/v2"
        assert replaced.created_at > aged.created_at
        assert await self._xmin(world, created.id) != before
        assert len(await self._stored(world, song)) == 1

    async def test_other_content_replaces_the_row_in_place(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        created, _ = await self._upsert(world, song, _analysis(120.0), analyzer="a/v1")

        replaced, _ = await self._upsert(world, song, _analysis(90.0), analyzer="a/v1")

        assert replaced.id == created.id
        assert float(replaced.bpm or 0) == 90.0

    async def test_the_two_sources_live_side_by_side(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()

        apex, _ = await self._upsert(world, song, _analysis(), analyzer="a/v1")
        suno, _ = await self._upsert(
            world, song, _analysis(), analyzer=None, source=AudioAnalysisSource.SUNO
        )

        assert apex.id != suno.id
        assert {row.source for row in await self._stored(world, song)} == {"apex", "suno"}

    @pytest.mark.parametrize(
        ("source", "analyzer"),
        [(AudioAnalysisSource.APEX, None), (AudioAnalysisSource.SUNO, "a/v1")],
    )
    async def test_the_table_refuses_an_analyzer_that_does_not_fit_the_source(
        self, analysis_world: AnalysisWorld, source: AudioAnalysisSource, analyzer: str | None
    ) -> None:
        world = analysis_world
        song = await world.song()

        with pytest.raises(IntegrityError) as caught:
            await self._upsert(world, song, _analysis(), analyzer=analyzer, source=source)

        assert violated_constraint(
            caught.value, frozenset({"ck_library_audio_analyses_analyzer"})
        ) == ("ck_library_audio_analyses_analyzer")
        assert await self._stored(world, song) == []

    async def test_an_analyzer_name_is_at_most_64_characters(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()

        with pytest.raises(DBAPIError, match="value too long"):
            await self._upsert(world, song, _analysis(), analyzer="x" * 65)

    async def test_deleting_the_analysis_keeps_the_job(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        job = (await world.request(song)).row
        await world.runner().run_once()
        done = await world.job(job.id)
        assert done is not None
        assert done.analysis_id is not None

        await world.sql("DELETE FROM library_audio_analyses WHERE id = :id", id=done.analysis_id)

        kept = await world.job(job.id)
        assert kept is not None
        assert (kept.status, kept.analysis_id, kept.analyzer) == (
            "succeeded",
            None,
            done.analyzer,
        )
