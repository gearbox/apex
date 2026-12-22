"""The analyzer's worker: polls the queue and runs one audio-analysis job at a time.

Only the class lives here; the analyzer process that composes a real beat tracker and runs it is
a separate piece. **The API never starts this worker.** Its work is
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

import asyncio
import traceback
from typing import TYPE_CHECKING, Final, NoReturn

import structlog

from src.workers.base import PeriodicWorker

if TYPE_CHECKING:
    from src.api.services.audio_analysis.runner import AudioAnalysisRunner

__all__ = ["WORKER_NAME", "AudioAnalysisTickError", "AudioAnalysisWorker"]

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
