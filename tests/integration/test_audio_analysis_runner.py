"""C8, C9, C16: the runner, end to end with a fake tracker, a real decode and real PostgreSQL."""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import msgspec
import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs

from src.api.schemas.events import StudioAudioAnalysisUpdatedPayload
from src.core.enums import (
    AudioAnalysisErrorCode,
    AudioAnalysisJobStatus,
    AudioAnalysisSource,
)
from src.db.models.library import LibraryAudioAnalysis
from src.db.models.storage import GenerationOutput, UserImage
from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository
from src.db.repositories.library_hold import LibraryHoldRepository
from src.studio.services.track_audio import AudioSource
from src.workers.audio_analysis import AudioAnalysisWorker
from tests.audio_analysis_support import (
    AnalysisWorld,
    FakeTracker,
    idle_transactions,
    make_wav,
    until,
)
from tests.db_locks import backend_pid, wait_until_blocked
from tests.track_audio_support import Racer, attach_body, audio_service, committed_track

if TYPE_CHECKING:
    from uuid import UUID


async def _analyses(world: AnalysisWorld, song_asset: UUID) -> list[LibraryAudioAnalysis]:
    async with world.factory() as session:
        result = await session.execute(
            select(LibraryAudioAnalysis).where(LibraryAudioAnalysis.upload_id == song_asset)
        )
        return list(result.scalars().all())


async def _run(world: AnalysisWorld, tracker: FakeTracker | None = None, **settings: Any) -> UUID:
    """Request an analysis of a fresh song, run the runner once; the job's id."""
    song = await world.song()
    request = await world.request(song)
    ran = await world.runner(tracker, **settings).run_once()
    assert ran
    return request.row.id


async def _output_audio(world: AnalysisWorld) -> tuple[Any, UUID, UUID]:
    """A track audio version backed by a generated audio output."""
    user = await world.world.user(product_id="vex")
    generation = await world.world.job(user)
    output = await world.world.output(user, generation, content_type="audio/wav")
    await world.sql(
        "UPDATE generation_outputs SET duration_ms = 6000, format = 'wav' WHERE id = :id",
        id=output.id,
    )
    track_id = await committed_track(world.world, user)
    async with world.factory() as session:
        audio = await audio_service(session).create(
            track_id,
            user.id,
            user.product_id,
            attach_body(output),
            source=AudioSource.upload(),
        )
        await session.commit()
    world.storage.objects[output.storage_key] = make_wav()
    return user, audio.id, output.id


class TestSuccess:
    async def test_a_job_is_analyzed_and_stored_with_no_transaction_open_meanwhile(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)
        tracker = FakeTracker()
        probes: list[int] = []
        loop = asyncio.get_running_loop()

        async def at_download() -> None:
            probes.append(await idle_transactions(world.engine))

        def at_analysis() -> None:
            probes.append(
                asyncio.run_coroutine_threadsafe(idle_transactions(world.engine), loop).result(10)
            )

        world.storage.on_download = at_download
        tracker.before_track = at_analysis

        assert await world.runner(tracker).run_once() is True

        job = await world.job(request.row.id)
        assert job is not None
        assert job.status == AudioAnalysisJobStatus.SUCCEEDED.value
        assert job.analyzer == "fake/v1+key/kk-v1"
        assert job.error_code is None
        assert job.attempts == 1
        assert job.lease_token is None
        assert job.started_at is not None
        assert job.finished_at is not None
        (stored,) = await _analyses(world, song.upload.id)
        assert job.analysis_id == stored.id
        assert stored.source == AudioAnalysisSource.APEX.value
        assert stored.analyzer == "fake/v1+key/kk-v1"
        assert [beat["t_ms"] for beat in stored.beats] == [500 * n for n in range(1, 11)]
        assert [beat["bar"] for beat in stored.beats] == [1, 2, 3, 4, 1, 2, 3, 4, 1, 2]
        assert stored.bpm is not None
        assert float(stored.bpm) == 120.0
        assert stored.time_signature == 4
        assert stored.key == "C major"
        assert stored.sections == []
        assert stored.partial is False
        assert probes == [0, 0]

    async def test_the_events_follow_every_committed_state(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)
        seen: list[tuple[str, str | None]] = []

        async def on_publish(_user: UUID, _kind: Any, payload: Any) -> None:
            # What a client does on an event: read the row. It must already say the same.
            row = await world.job(payload.job_id)
            assert row is not None
            seen.append((payload.status, row.status))

        world.bus.on_publish = on_publish
        await world.runner().run_once()

        payloads = world.events_of(request.row.id)
        assert [p.status for p in payloads] == ["queued", "running", "succeeded"]
        assert seen[-2:] == [("running", "running"), ("succeeded", "succeeded")]
        done = payloads[-1]
        job = await world.job(request.row.id)
        assert job is not None
        assert done.analysis_id == job.analysis_id
        assert done.audio_version_id == song.audio_id
        assert done.error_code is None

    async def test_a_second_analysis_replaces_the_row_in_place(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        first = await world.request(song)
        await world.runner().run_once()
        (before,) = await _analyses(world, song.upload.id)

        second = await world.request(song)
        assert second.created
        assert second.row.id != first.row.id
        await world.runner(FakeTracker("fake/v2", beats=(1.0, 2.0, 3.0))).run_once()

        (after,) = await _analyses(world, song.upload.id)
        assert after.id == before.id
        assert after.analyzer == "fake/v2+key/kk-v1"
        assert len(after.beats) == 3
        job = await world.job(second.row.id)
        assert job is not None
        assert job.analysis_id == before.id

    async def test_nothing_queued_is_nothing_to_do(self, analysis_world: AnalysisWorld) -> None:
        assert await analysis_world.runner().run_once() is False


class TestFailures:
    async def _failed(
        self, world: AnalysisWorld, job_id: UUID, code: AudioAnalysisErrorCode
    ) -> None:
        job = await world.job(job_id)
        assert job is not None
        assert (job.status, job.error_code) == (AudioAnalysisJobStatus.FAILED.value, code.value)
        assert job.lease_token is None
        assert job.analysis_id is None
        payloads = world.events_of(job_id)
        assert [p.status for p in payloads][-1] == "failed"
        assert payloads[-1].error_code == code.value

    async def test_a_missing_object_is_input_missing(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)
        del world.storage.objects[song.upload.storage_key]

        await world.runner().run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.INPUT_MISSING)
        assert await _analyses(world, song.upload.id) == []

    async def test_corrupt_bytes_are_decode_failed(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song(wav=b"definitely not audio" * 100)
        request = await world.request(song)

        await world.runner().run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.DECODE_FAILED)

    async def test_an_empty_file_is_decode_failed(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song(wav=b"")
        request = await world.request(song)

        await world.runner().run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.DECODE_FAILED)

    async def test_a_job_longer_than_the_maximum_is_refused_before_any_download(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song(duration_ms=6000)
        request = await world.request(song)
        downloads: list[int] = []

        async def count() -> None:
            downloads.append(1)

        world.storage.on_download = count

        await world.runner(max_duration_seconds=3).run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.AUDIO_TOO_LONG)
        assert downloads == []

    async def test_a_file_longer_than_it_said_is_refused_after_the_decode(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        # The snapshot says 3 s; the file holds 6 s.
        song = await world.song(duration_ms=3000, wav=make_wav(6.0))
        request = await world.request(song)

        await world.runner(max_duration_seconds=3).run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.AUDIO_TOO_LONG)

    async def test_no_beats_found_stores_nothing(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)

        await world.runner(FakeTracker(beats=(), downbeats=())).run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.NO_BEATS_FOUND)
        assert await _analyses(world, song.upload.id) == []

    async def test_any_other_error_is_analysis_failed_and_logs_only_its_type(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)
        tracker = FakeTracker()
        tracker.error = RuntimeError("secret user text /users/abc/uploads/x.wav")

        with capture_logs() as logs:
            await world.runner(tracker).run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.ANALYSIS_FAILED)
        rendered = repr(logs)
        assert "secret user text" not in rendered
        assert "/users/" not in rendered
        errors = [entry for entry in logs if entry["event"] == "audio_analysis.unexpected_error"]
        assert [entry["exc_type"] for entry in errors] == ["RuntimeError"]

    async def test_a_timeout_fails_the_job_and_the_worker_waits_for_the_thread(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        slow = await world.song()
        later = await world.song()
        first = await world.request(slow)
        second = await world.request(later)
        tracker = FakeTracker()
        tracker.gate = gate = threading.Event()
        runner = world.runner(tracker, deadline_seconds=2)
        worker = AudioAnalysisWorker(runner=runner, interval_seconds=1)

        # The tick claims the oldest job and runs it in its own task.
        await worker.run_once()
        assert worker.is_analyzing
        await until(lambda: not worker.is_analyzing)

        await self._failed(world, first.row.id, AudioAnalysisErrorCode.TIMEOUT)
        # The job is over, but its thread is not: nothing new is claimed.
        assert runner.is_busy
        await worker.run_once()
        queued = await world.job(second.row.id)
        assert queued is not None
        assert queued.status == AudioAnalysisJobStatus.QUEUED.value
        assert tracker.calls == 1

        gate.set()
        assert await asyncio.to_thread(tracker.finished.wait, 10)
        await until(lambda: not runner.is_busy)
        tracker.gate = None
        await worker.run_once()
        await until(lambda: not worker.is_analyzing)

        done = await world.job(second.row.id)
        assert done is not None
        assert done.status == AudioAnalysisJobStatus.SUCCEEDED.value
        await worker.stop()

    async def test_a_deleted_asset_takes_its_job_with_it_and_leaves_no_orphan(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)

        async def delete_the_asset() -> None:
            # Free the hold (delete the audio version), then the file itself: the job's foreign
            # key cascades, so the claimed job disappears with its asset.
            async with world.factory() as session:
                await audio_service(session).delete(
                    song.audio_id, song.user.id, song.user.product_id
                )
                await session.commit()
            await world.sql("DELETE FROM user_images WHERE id = :id", id=song.upload.id)

        world.storage.on_download = delete_the_asset
        with capture_logs() as logs:
            await world.runner().run_once()

        assert await world.job(request.row.id) is None
        assert await _analyses(world, song.upload.id) == []
        assert [e["event"] for e in logs if e["event"] == "audio_analysis.lease_lost"] == [
            "audio_analysis.lease_lost"
        ]

    @pytest.mark.parametrize("asset_kind", ["upload", "output"])
    async def test_asset_delete_during_store_waits_for_analysis_then_cascades_it(
        self,
        analysis_world: AnalysisWorld,
        monkeypatch: pytest.MonkeyPatch,
        asset_kind: str,
    ) -> None:
        world = analysis_world
        if asset_kind == "upload":
            song = await world.song()
            user = song.user
            audio_id = song.audio_id
            asset_id = song.upload.id
            asset_model = UserImage
            query_asset = LibraryAudioAnalysis.upload_id
        else:
            user, audio_id, asset_id = await _output_audio(world)
            asset_model = GenerationOutput
            query_asset = LibraryAudioAnalysis.output_id
        request = await world.request(audio_id, user)
        async with world.factory() as session:
            await audio_service(session).delete(audio_id, user.id, user.product_id)
            await session.commit()

        runner = world.runner()
        claimed = await runner.claim()
        assert claimed is not None
        in_upsert = asyncio.Event()
        release_upsert = asyncio.Event()
        original_upsert = LibraryAudioAnalysisRepository.upsert

        async def pause_upsert(
            repository: LibraryAudioAnalysisRepository, *args: Any, **kwargs: Any
        ) -> Any:
            in_upsert.set()
            await release_upsert.wait()
            return await original_upsert(repository, *args, **kwargs)

        monkeypatch.setattr(LibraryAudioAnalysisRepository, "upsert", pause_upsert)
        process = asyncio.create_task(runner.process(claimed))

        async def delete_asset(session: Any) -> None:
            await session.execute(delete(asset_model).where(asset_model.id == asset_id))

        racer = Racer(world.world, delete_asset)
        try:
            await asyncio.wait_for(in_upsert.wait(), 10)
            await racer.start()
            await racer.blocked(world.engine)
            release_upsert.set()
            await process
            deleted = await racer.outcome()
        finally:
            release_upsert.set()
            if not process.done():
                await process
            if racer.task is not None and not racer.task.done():
                await racer.outcome()

        assert not isinstance(deleted, BaseException), deleted
        assert await world.job(request.row.id) is None
        async with world.factory() as session:
            assert await session.get(asset_model, asset_id) is None
            assert (
                await session.scalar(select(LibraryAudioAnalysis.id).where(query_asset == asset_id))
                is None
            )

    async def test_asset_delete_that_wins_makes_the_store_lose_its_claim(
        self, analysis_world: AnalysisWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)
        async with world.factory() as session:
            await audio_service(session).delete(song.audio_id, song.user.id, song.user.product_id)
            await session.commit()

        runner = world.runner()
        claimed = await runner.claim()
        assert claimed is not None
        delete_started = asyncio.Event()
        release_delete = asyncio.Event()

        async def delete_asset(session: Any) -> None:
            await session.execute(delete(UserImage).where(UserImage.id == song.upload.id))
            delete_started.set()
            await release_delete.wait()

        racer = Racer(world.world, delete_asset)
        await racer.start()
        await asyncio.wait_for(delete_started.wait(), 10)

        blocked_pid: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        original_lock = LibraryHoldRepository.lock_upload

        async def observe_lock(
            repository: LibraryHoldRepository,
            upload_id: UUID,
            *,
            user_id: UUID,
            product_id: str,
        ) -> Any:
            blocked_pid.set_result(await backend_pid(repository._session))
            return await original_lock(
                repository, upload_id, user_id=user_id, product_id=product_id
            )

        monkeypatch.setattr(LibraryHoldRepository, "lock_upload", observe_lock)
        process = asyncio.create_task(runner.process(claimed))
        try:
            await wait_until_blocked(world.engine, await asyncio.wait_for(blocked_pid, 10))
            with capture_logs() as logs:
                release_delete.set()
                deleted = await racer.outcome()
                await process
        finally:
            release_delete.set()
            if racer.task is not None and not racer.task.done():
                await racer.outcome()
            if not process.done():
                await process

        assert not isinstance(deleted, BaseException), deleted
        assert await world.job(request.row.id) is None
        assert await _analyses(world, song.upload.id) == []
        assert any(entry["event"] == "audio_analysis.lease_lost" for entry in logs)

    async def test_a_refused_write_fails_the_job_and_leaves_no_row(
        self, analysis_world: AnalysisWorld, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)

        class _Refused(Exception):
            constraint_name = "ck_library_audio_analyses_beats_size"

        async def refuse(*_args: object, **_kwargs: object) -> None:
            raise IntegrityError("INSERT", {}, _Refused())

        monkeypatch.setattr(LibraryAudioAnalysisRepository, "upsert", refuse)

        await world.runner().run_once()

        await self._failed(world, request.row.id, AudioAnalysisErrorCode.ANALYSIS_FAILED)
        assert await _analyses(world, song.upload.id) == []

    async def test_a_lost_lease_writes_nothing(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)
        runner = world.runner()
        claimed = await runner.claim()
        assert claimed is not None
        # Another claim took over: the token this runner holds no longer matches.
        await world.sql(
            "UPDATE audio_analysis_jobs SET lease_token = :token WHERE id = :id",
            token=uuid4(),
            id=claimed.id,
        )

        with capture_logs() as logs:
            await runner.process(claimed)

        job = await world.job(request.row.id)
        assert job is not None
        assert job.status == AudioAnalysisJobStatus.RUNNING.value
        assert job.analysis_id is None
        assert await _analyses(world, song.upload.id) == []
        assert any(e["event"] == "audio_analysis.lease_lost" for e in logs)
        # No failure and no success was announced either.
        assert [p.status for p in world.events_of(request.row.id)] == ["queued", "running"]

    async def test_a_lost_lease_on_failure_writes_nothing_either(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        song = await world.song(wav=b"junk")
        request = await world.request(song)
        runner = world.runner()
        claimed = await runner.claim()
        assert claimed is not None
        await world.sql(
            "UPDATE audio_analysis_jobs SET lease_token = :token WHERE id = :id",
            token=uuid4(),
            id=claimed.id,
        )

        with capture_logs() as logs:
            await runner.process(claimed)

        job = await world.job(request.row.id)
        assert job is not None
        assert job.status == AudioAnalysisJobStatus.RUNNING.value
        assert any(e["event"] == "audio_analysis.lease_lost" for e in logs)

    async def test_an_unclaimed_job_cannot_be_processed(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        request = await world.request(await world.song())

        with pytest.raises(ValueError, match="claimed"):
            await world.runner().process(request.row)


class TestEvents:
    async def test_they_carry_ids_a_status_and_a_code_only(self) -> None:
        names = {field.name for field in msgspec.structs.fields(StudioAudioAnalysisUpdatedPayload)}

        assert names == {"job_id", "audio_version_id", "status", "error_code", "analysis_id"}

    async def test_a_failing_bus_does_not_fail_the_job(self, analysis_world: AnalysisWorld) -> None:
        world = analysis_world
        song = await world.song()
        request = await world.request(song)

        async def explode(*_args: object) -> None:
            raise ConnectionError("redis is down")

        world.bus.on_publish = explode
        with capture_logs() as logs:
            await world.runner().run_once()

        job = await world.job(request.row.id)
        assert job is not None
        assert job.status == AudioAnalysisJobStatus.SUCCEEDED.value
        assert any(e["event"] == "audio_analysis.event_publish_failed" for e in logs)
        assert "redis is down" not in repr(logs)

    async def test_the_claim_is_published_after_it_committed(
        self, analysis_world: AnalysisWorld
    ) -> None:
        world = analysis_world
        request = await world.request(await world.song())
        states: list[str] = []

        async def on_publish(_user: UUID, _kind: Any, payload: Any) -> None:
            row = await world.job(payload.job_id)
            assert row is not None
            states.append(row.status)

        world.bus.on_publish = on_publish
        claimed = await world.runner().claim()

        assert claimed is not None
        assert claimed.id == request.row.id
        assert states == ["running"]


async def test_the_runner_reads_no_other_users_asset(analysis_world: AnalysisWorld) -> None:
    world = analysis_world
    song = await world.song()
    request = await world.request(song)
    # The job names an asset of another user (cannot happen through the API): not found.
    stranger = await world.world.user(product_id="synthara")
    await world.sql(
        "UPDATE audio_analysis_jobs SET user_id = :user WHERE id = :id",
        user=stranger.id,
        id=request.row.id,
    )

    await world.runner().run_once()

    job = await world.job(request.row.id)
    assert job is not None
    assert job.error_code == AudioAnalysisErrorCode.INPUT_MISSING.value
