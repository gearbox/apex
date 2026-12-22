"""Audio analysis, the analyzer's side: claim one job, decode, analyze, store the result.

Written for the analyzer process, not the API: every collaborator comes through the constructor (a
session factory, storage, the event publisher, a :class:`~src.audio_analysis.MusicalAnalyzer` and
the numbers it needs), and nothing is read from settings or module state.

A job takes these steps, and **no database transaction is open across a download, a decode or the
analysis**:

1. claim the oldest queued job (one short transaction, then an event);
2. read the storage key in one short read transaction;
3. download to a temporary directory;
4. decode with ffmpeg;
5. analyze in a thread, so the event loop (heartbeat, Redis) stays alive;
6. one transaction: lock the asset, then the claimed job, write the analysis as ``apex``, and
   complete the job;
7. publish.

Every write after the claim is guarded by the claim's ``lease_token``: an analyzer that lost its
lease writes nothing. Steps 2 to 5 share one deadline.

A timeout cannot stop the thread. The job is failed, and :attr:`AudioAnalysisRunner.is_busy` stays
true until the thread returns, so the worker claims nothing new meanwhile (two analyses never run
in one process). A thread that never returns is the container's restart policy's to end.

Logs carry ids, the kind, codes, counts and timings, never a storage key or a file name.
"""

from __future__ import annotations

import asyncio
import tempfile
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

import structlog
from sqlalchemy.exc import IntegrityError

from src.api.services.audio_analysis.decode import AudioDecodeError, decode_audio
from src.api.services.storage import StorageNotFoundError
from src.audio_analysis import NoBeatsFound
from src.core.enums import AudioAnalysisErrorCode, AudioAnalysisJobKind, AudioAnalysisSource
from src.core.library_ref import AssetRef, LibraryAssetSource
from src.db.repositories.audio_analysis_jobs import AudioAnalysisJobRepository
from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository
from src.db.repositories.library_hold import LibraryHoldRepository
from src.db.repositories.output import OutputRepository
from src.db.repositories.user_image import UserImageRepository

if TYPE_CHECKING:
    from concurrent.futures import Future
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.audio_analysis.events import AudioAnalysisEvents
    from src.audio_analysis import DecodedAudio, MusicalAnalyzer, MusicalResult
    from src.core.config import Settings
    from src.db.models.library import AudioAnalysisJob

__all__ = ["AnalysisStorage", "AudioAnalysisRunner", "RunnerSettings"]

logger = structlog.get_logger(__name__)

_KIND: Final = AudioAnalysisJobKind.MUSICAL


class AnalysisStorage(Protocol):
    """The part of object storage the runner uses (``R2StorageService`` satisfies it).

    ``download`` raises :class:`~src.api.services.storage.StorageNotFoundError` for a missing
    object.
    """

    async def download(self, storage_key: str) -> bytes: ...


@dataclass(frozen=True, slots=True)
class RunnerSettings:
    """The numbers the runner needs."""

    lease_seconds: int
    """How long a claim is the analyzer's alone; must exceed ``deadline_seconds``."""
    deadline_seconds: int
    """One deadline for the storage read, the download, the decode and the analysis."""
    max_duration_seconds: int
    """Audio longer than this is refused (``audio_too_long``)."""

    @classmethod
    def from_settings(cls, settings: Settings) -> RunnerSettings:
        return cls(
            lease_seconds=settings.audio_analysis_lease_seconds,
            deadline_seconds=settings.audio_analysis_deadline_seconds,
            max_duration_seconds=settings.audio_analysis_max_duration_seconds,
        )


class _JobFailed(Exception):
    """The job cannot be completed; ``code`` is why."""

    def __init__(self, code: AudioAnalysisErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


def _asset_of(job: AudioAnalysisJob) -> AssetRef:
    if job.upload_id is not None:
        return AssetRef(LibraryAssetSource.UPLOAD, job.upload_id)
    if job.output_id is not None:
        return AssetRef(LibraryAssetSource.OUTPUT, job.output_id)
    raise RuntimeError("an analysis job names no asset")  # the table CHECK rules this out


class AudioAnalysisRunner:
    """One job at a time. Claim with :meth:`claim`, run with :meth:`process`."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        storage: AnalysisStorage,
        events: AudioAnalysisEvents,
        analyzer: MusicalAnalyzer,
        settings: RunnerSettings,
    ) -> None:
        """Create the runner.

        Args:
            sessions: Opens its own short transactions.
            storage: Where the audio is downloaded from.
            events: Publishes after each commit (a bus that never raises).
            analyzer: The analysis, run in a worker thread.
            settings: Lease, deadline and the longest audio.
        """
        self._sessions = sessions
        self._storage = storage
        self._events = events
        self._analyzer = analyzer
        self._settings = settings
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio-analysis")
        self._thread: Future[MusicalResult] | None = None

    @property
    def is_busy(self) -> bool:
        """Whether an analysis thread is still running, even if its job already failed (a
        timeout cannot stop it). The worker claims nothing while this is true."""
        return self._thread is not None and not self._thread.done()

    def close(self) -> None:
        """Stop accepting work without waiting here for a running thread.

        Python joins executor threads when the process exits, so process shutdown can still wait
        for an analysis that outlives the worker's drain timeout.
        """
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def run_once(self) -> bool:
        """Claim one job and run it; whether there was one."""
        job = await self.claim()
        if job is None:
            return False
        await self.process(job)
        return True

    # ----------------------------------------------------------------------------------------
    # claiming
    # ----------------------------------------------------------------------------------------

    async def claim(self) -> AudioAnalysisJob | None:
        """Lease the oldest queued job and tell its owner."""
        async with self._sessions() as session:
            job = await AudioAnalysisJobRepository(session).claim_next(
                kind=_KIND, lease_seconds=self._settings.lease_seconds
            )
            await session.commit()
        if job is not None:
            await self._events.job_updated(job)
        return job

    # ----------------------------------------------------------------------------------------
    # running
    # ----------------------------------------------------------------------------------------

    async def process(self, job: AudioAnalysisJob) -> None:
        """Analyze the claimed job, or fail it. A cancelled run writes nothing: the job stays
        ``running`` until its lease runs out and the sweep takes it back.

        Raises:
            ValueError: ``job`` is not a claimed row.
        """
        lease_token = job.lease_token
        if lease_token is None:
            raise ValueError("process needs a claimed job")
        try:
            result = await self._analyze(job)
            await self._store(job, lease_token, result)
        except _JobFailed as exc:
            await self._fail(job, lease_token, exc.code)
        except AudioDecodeError as exc:
            await self._fail(job, lease_token, exc.code)
        except TimeoutError:
            logger.warning(
                "audio_analysis.deadline_exceeded",
                job_id=str(job.id),
                deadline_s=self._settings.deadline_seconds,
            )
            await self._fail(job, lease_token, AudioAnalysisErrorCode.TIMEOUT)
        except Exception as exc:  # the job boundary: a message can quote user data
            logger.error(  # noqa: TRY400 - an exception message can quote user data
                "audio_analysis.unexpected_error",
                job_id=str(job.id),
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            await self._fail(job, lease_token, AudioAnalysisErrorCode.ANALYSIS_FAILED)

    async def _analyze(self, job: AudioAnalysisJob) -> MusicalResult:
        """Steps 2 to 5, under one deadline and with no transaction open."""
        if job.duration_ms > self._settings.max_duration_seconds * 1000:
            raise _JobFailed(AudioAnalysisErrorCode.AUDIO_TOO_LONG)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.deadline_seconds
        async with asyncio.timeout_at(deadline):
            storage_key = await self._storage_key(job)
            with tempfile.TemporaryDirectory(
                prefix="apex-audio-analysis-", ignore_cleanup_errors=True
            ) as workdir:
                path = Path(workdir) / "audio"
                await self._download(storage_key, path)
                started = loop.time()
                audio = await decode_audio(
                    path,
                    max_seconds=self._settings.max_duration_seconds,
                    timeout_seconds=max(deadline - loop.time(), 0.001),
                )
                decoded = loop.time()
            result = await self._run_analyzer(audio, job.duration_ms)
        logger.info(
            "audio_analysis.analyzed",
            job_id=str(job.id),
            kind=_KIND.value,
            audio_ms=job.duration_ms,
            beats=len(result.analysis.beats),
            decode_ms=int((decoded - started) * 1000),
            analyze_ms=int((loop.time() - decoded) * 1000),
        )
        return result

    async def _storage_key(self, job: AudioAnalysisJob) -> str:
        """The asset's storage key, if the asset is still the job owner's. One short read."""
        asset = _asset_of(job)
        async with self._sessions() as session:
            if asset.source is LibraryAssetSource.UPLOAD:
                upload = (
                    await UserImageRepository(session).get_many(
                        [asset.asset_id], user_id=job.user_id
                    )
                ).get(asset.asset_id)
                found = (upload.storage_key, upload.product_id) if upload is not None else None
            else:
                output = (
                    await OutputRepository(session).get_many([asset.asset_id], user_id=job.user_id)
                ).get(asset.asset_id)
                found = (output.storage_key, output.product_id) if output is not None else None
        if found is None or found[1] != job.product_id:
            raise _JobFailed(AudioAnalysisErrorCode.INPUT_MISSING)
        return found[0]

    async def _download(self, storage_key: str, destination: Path) -> None:
        try:
            data = await self._storage.download(storage_key)
        except StorageNotFoundError:
            raise _JobFailed(AudioAnalysisErrorCode.INPUT_MISSING) from None
        await asyncio.to_thread(destination.write_bytes, data)

    async def _run_analyzer(self, audio: DecodedAudio, duration_ms: int) -> MusicalResult:
        """Run the analysis in the runner's one thread. Cancelling the wait leaves the thread
        running, and :attr:`is_busy` says so."""
        future = self._executor.submit(self._analyzer.analyze, audio, duration_ms)
        self._thread = future
        try:
            return await asyncio.wrap_future(future)
        except NoBeatsFound:
            raise _JobFailed(AudioAnalysisErrorCode.NO_BEATS_FOUND) from None

    # ----------------------------------------------------------------------------------------
    # finishing
    # ----------------------------------------------------------------------------------------

    async def _store(self, job: AudioAnalysisJob, lease_token: UUID, result: MusicalResult) -> None:
        """Lock asset then job, write the analysis and complete: one transaction, or nothing."""
        async with self._sessions() as session:
            holds = LibraryHoldRepository(session)
            asset = _asset_of(job)
            if asset.source is LibraryAssetSource.UPLOAD:
                locked_asset = await holds.lock_upload(
                    asset.asset_id, user_id=job.user_id, product_id=job.product_id
                )
            else:
                locked_asset = await holds.lock_output(
                    asset.asset_id, user_id=job.user_id, product_id=job.product_id
                )
            if locked_asset is None:
                raise _JobFailed(AudioAnalysisErrorCode.INPUT_MISSING)
            jobs = AudioAnalysisJobRepository(session)
            if await jobs.lock_claimed(job.id, lease_token) is None:
                logger.warning("audio_analysis.lease_lost", job_id=str(job.id))
                return
            try:
                async with session.begin_nested():
                    row, _ = await LibraryAudioAnalysisRepository(session).upsert(
                        _asset_of(job),
                        AudioAnalysisSource.APEX,
                        result.analysis,
                        analyzer=result.analyzer,
                    )
            except IntegrityError:
                # The asset is locked until commit, so its foreign key cannot fail here: the
                # analysis broke a limit of the table. No row was written.
                failed = await jobs.fail_running(
                    job.id, lease_token, error_code=AudioAnalysisErrorCode.ANALYSIS_FAILED
                )
                await session.commit()
                if failed is not None:
                    await self._published_failure(failed)
                return
            done = await jobs.complete(
                job.id, lease_token, analysis_id=row.id, analyzer=result.analyzer
            )
            if done is None:  # pragma: no cover - the row is locked under this claim
                raise RuntimeError("a locked analysis job was not completed")
            await session.commit()
        logger.info(
            "audio_analysis.completed",
            job_id=str(done.id),
            kind=done.kind,
            attempts=done.attempts,
            partial=result.analysis.partial,
        )
        await self._events.job_updated(done)

    async def _fail(
        self, job: AudioAnalysisJob, lease_token: UUID, code: AudioAnalysisErrorCode
    ) -> None:
        async with self._sessions() as session:
            row = await AudioAnalysisJobRepository(session).fail_running(
                job.id, lease_token, error_code=code
            )
            await session.commit()
        if row is None:
            logger.warning("audio_analysis.lease_lost", job_id=str(job.id))
            return
        await self._published_failure(row)

    async def _published_failure(self, row: AudioAnalysisJob) -> None:
        logger.warning(
            "audio_analysis.failed",
            job_id=str(row.id),
            kind=row.kind,
            error_code=row.error_code,
            attempts=row.attempts,
        )
        await self._events.job_updated(row)
