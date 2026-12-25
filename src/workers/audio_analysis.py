"""The standalone analyzer process and its worker for audio-analysis jobs.

The process loads the configured Beat This! checkpoint, opens its service connections and polls
the queue. Its ``--check`` preflight loads the checkpoint and exits without opening connections.
**The API never starts this worker.** Its work is
:class:`~src.api.services.audio_analysis.runner.AudioAnalysisRunner`'s.

A tick claims at most one job and runs it **in its own task**: an analysis takes seconds to
minutes, and awaiting it would leave the heartbeat stale. While a job runs, ticks do nothing, and
neither do they while the thread of a job that timed out is still alive (the runner's
``is_busy``: a thread cannot be stopped). On shutdown the job gets the drain budget and is then
cancelled: its job stays ``running`` until its lease runs out and the API's sweep takes it back.

There is no leader lease: ``FOR UPDATE SKIP LOCKED`` makes concurrent analyzers safe, so replicas
can scale.
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
import time
import traceback
from typing import TYPE_CHECKING, Final, Literal, NoReturn

import structlog

from src.workers.base import PeriodicWorker

if TYPE_CHECKING:
    from src.api.services.audio_analysis.runner import AudioAnalysisRunner
    from src.audio_analysis import MusicalAnalyzer
    from src.core.config import Settings

__all__ = [
    "WORKER_NAME",
    "AudioAnalysisTickError",
    "AudioAnalysisWorker",
    "build_musical_analyzer",
    "main",
]

logger = structlog.get_logger(__name__)

WORKER_NAME: Final = "audio_analysis"


class AudioAnalysisTickError(RuntimeError):
    """A tick failed. Carries only the cause's *type*: a database error's message can quote the
    parameters of the statement."""


def _no_redis() -> NoReturn:
    raise RuntimeError("the audio analysis worker holds no leader lease and needs no Redis")


class AudioAnalysisWorker(PeriodicWorker):
    """Claims one job at a time and runs it."""

    def __init__(
        self,
        *,
        runner: AudioAnalysisRunner,
        interval_seconds: float,
        drain_timeout_seconds: float = 30.0,
    ) -> None:
        """Create the worker.

        Args:
            runner: Claims and runs the jobs.
            interval_seconds: The poll interval.
            drain_timeout_seconds: How long a running job may finish after ``stop()``.
        """
        super().__init__(
            name=WORKER_NAME,
            interval_seconds=interval_seconds,
            drain_timeout_seconds=drain_timeout_seconds,
            use_leader_lease=False,
            redis_enabled=False,
            redis_client_factory=_no_redis,
        )
        self._runner = runner
        self._drain = drain_timeout_seconds
        self._job: asyncio.Task[None] | None = None

    @property
    def is_analyzing(self) -> bool:
        """Whether this process is running a job right now."""
        return self._job is not None and not self._job.done()

    async def run_once(self) -> None:
        """One tick: when nothing runs (not even a thread left over from a timeout), claim the
        oldest queued job and start it.

        Raises:
            AudioAnalysisTickError: The claim failed.
        """
        if self.is_analyzing or self._runner.is_busy:
            return
        try:
            job = await self._runner.claim()
        except Exception as exc:  # the tick guard: re-raised below, minus the message
            logger.error(  # noqa: TRY400 - an exception message can quote user data
                "audio_analysis.tick_failed",
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            raise AudioAnalysisTickError(type(exc).__name__) from None
        if job is None:
            return
        self._job = asyncio.create_task(self._runner.process(job), name=f"audio-analysis-{job.id}")
        self._job.add_done_callback(self._job_done)

    def _job_done(self, job: asyncio.Task[None]) -> None:
        if job.cancelled():
            return
        if (exc := job.exception()) is not None:  # recording the failure failed: the lease ends it
            logger.error(
                "audio_analysis.job_failed", task=job.get_name(), exc_type=type(exc).__name__
            )

    async def stop(self) -> None:
        """Stop ticking, then give a running job the drain budget before cancelling it."""
        await super().stop()
        job = self._job
        if job is not None and not job.done():
            _, still_running = await asyncio.wait({job}, timeout=self._drain)
            if still_running:
                logger.warning("audio_analysis.drain_timeout")
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
        self._runner.close()


# -- standalone analyzer process -----------------------------------------------------------------


_StartupReason = Literal[
    "studio_disabled", "r2_not_configured", "checkpoint_missing", "model_load_failed"
]


class _StartupFailure(Exception):
    """A safe startup failure with no setting value or exception message."""

    def __init__(self, reason: _StartupReason, exc_type: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.exc_type = exc_type


def build_musical_analyzer(settings: Settings) -> MusicalAnalyzer:
    """Compose the configured Beat This! tracker with the pure key estimator.

    The optional adapter is imported here so importing the worker class in the API never loads
    PyTorch or Beat This!.
    """
    from src.audio_analysis import KrumhanslKeyEstimator, MusicalAnalyzer
    from src.audio_analysis.beat_this_tracker import BeatThisTracker

    tracker = BeatThisTracker(
        settings.audio_analysis_checkpoint,
        checkpoint_dir=settings.audio_analysis_checkpoint_dir,
        threads=settings.audio_analysis_torch_threads,
    )
    return MusicalAnalyzer(tracker, KrumhanslKeyEstimator())


def _load_startup_analyzer(settings: Settings) -> tuple[MusicalAnalyzer, float]:
    """Validate process prerequisites and load the model before opening any connections."""
    if not settings.studio_enabled:
        raise _StartupFailure("studio_disabled")
    if not settings.r2_configured:
        raise _StartupFailure("r2_not_configured")
    checkpoint_path = settings.audio_analysis_checkpoint_dir / (
        f"{settings.audio_analysis_checkpoint}.ckpt"
    )
    if not checkpoint_path.is_file():
        raise _StartupFailure("checkpoint_missing")

    started = time.perf_counter()
    try:
        analyzer = build_musical_analyzer(settings)
    except Exception as exc:
        raise _StartupFailure("model_load_failed", type(exc).__name__) from None
    return analyzer, time.perf_counter() - started


def _log_startup_failure(failure: _StartupFailure) -> None:
    """Emit exactly one structured event without logging settings or exception text."""
    match failure.reason:
        case "studio_disabled":
            logger.error("audio_analysis_worker.studio_disabled")
        case "r2_not_configured":
            logger.error("audio_analysis_worker.r2_not_configured")
        case "checkpoint_missing":
            logger.error("audio_analysis_worker.checkpoint_missing")
        case "model_load_failed":
            logger.error(
                "audio_analysis_worker.model_load_failed", exc_type=failure.exc_type or "Unknown"
            )


def _check(settings: Settings) -> int:
    """Run preflight checks and load the checkpoint without opening service connections."""
    try:
        _load_startup_analyzer(settings)
    except _StartupFailure as failure:
        _log_startup_failure(failure)
        return 1
    logger.info("audio_analysis_worker.check_passed")
    return 0


async def _run(settings: Settings, shutdown: asyncio.Event) -> int:
    """Open the analyzer's resources, run its worker and close everything on shutdown."""
    try:
        analyzer, load_seconds = _load_startup_analyzer(settings)
    except _StartupFailure as failure:
        _log_startup_failure(failure)
        return 1

    from src.api.services.audio_analysis.events import AudioAnalysisEvents
    from src.api.services.audio_analysis.runner import AudioAnalysisRunner, RunnerSettings
    from src.api.services.event_bus import EventBus
    from src.api.services.storage import R2StorageService, R2StorageSettings
    from src.core.redis import (
        close_redis_pool,
        init_operational_redis_pool,
        init_redis_pool,
    )
    from src.db import init_db

    db_manager = None
    storage: R2StorageService | None = None
    worker: AudioAnalysisWorker | None = None
    try:
        db_manager = init_db(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            echo=settings.db_echo,
        )
        if settings.redis_url is not None:
            init_redis_pool(
                settings.redis_url,
                socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
                socket_timeout=settings.redis_socket_timeout_seconds,
                health_check_interval=settings.redis_health_check_interval_seconds,
                max_connections=settings.redis_max_connections,
            )
            init_operational_redis_pool(
                settings.redis_url,
                socket_connect_timeout=settings.redis_operational_socket_connect_timeout_seconds,
                socket_timeout=settings.redis_operational_socket_timeout_seconds,
                health_check_interval=settings.redis_health_check_interval_seconds,
                max_connections=settings.redis_operational_max_connections,
            )
        storage = R2StorageService(
            R2StorageSettings(
                account_id=settings.r2_account_id,
                access_key_id=settings.r2_access_key_id,
                secret_access_key=settings.r2_secret_access_key,
                bucket_name=settings.r2_bucket_name,
                retention_days=settings.retention_days,
                max_upload_size_mb=settings.max_upload_size_mb,
                audio_upload_max_mb=settings.audio_upload_max_mb,
            )
        )
        runner = AudioAnalysisRunner(
            sessions=db_manager.session_factory,
            storage=storage,
            events=AudioAnalysisEvents(EventBus(enabled=settings.redis_url is not None)),
            analyzer=analyzer,
            settings=RunnerSettings.from_settings(settings),
        )
        worker = AudioAnalysisWorker(
            runner=runner,
            interval_seconds=settings.audio_analysis_poll_interval_seconds,
        )
        await worker.start()
        logger.info(
            "audio_analysis_worker.ready",
            checkpoint=settings.audio_analysis_checkpoint,
            torch_threads=settings.audio_analysis_torch_threads,
            model_load_ms=round(load_seconds * 1000),
        )
        await shutdown.wait()
        logger.info("audio_analysis_worker.shutting_down")
    finally:
        try:
            if worker is not None:
                await worker.stop()
        finally:
            try:
                if storage is not None:
                    await storage.close()
            finally:
                try:
                    if db_manager is not None:
                        await db_manager.close()
                finally:
                    if settings.redis_url is not None:
                        await close_redis_pool()
    logger.info("audio_analysis_worker.stopped")
    return 0


async def _serve(settings: Settings) -> int:
    """Install SIGINT/SIGTERM handlers and run until shutdown is requested."""
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown.set)
    try:
        return await _run(settings, shutdown)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.remove_signal_handler(sig)


def main() -> int:
    """Run the standalone analyzer or its connection-free ``--check`` preflight."""
    parser = argparse.ArgumentParser(description="Studio audio-analysis worker")
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate the worker prerequisites and load the configured model, then exit",
    )
    args = parser.parse_args()

    from src.core.config import get_settings
    from src.core.logging import configure_logging

    settings = get_settings()
    configure_logging(settings)
    if args.check:
        return _check(settings)
    try:
        return asyncio.run(_serve(settings))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
