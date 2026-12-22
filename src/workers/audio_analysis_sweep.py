"""Periodic sweep of the audio-analysis queue, run in the API process.

It lives in the API, not in the analyzer, so queued jobs still fail (``analyzer_unavailable``) and
expired leases are still taken back while no analyzer is up. Leader-elected like the other
in-process workers: one process sweeps. Started only when ``AUDIO_ANALYSIS_ENABLED``. The work is
:class:`~src.api.services.audio_analysis.sweep.AudioAnalysisSweeper`'s.
"""

from __future__ import annotations

import traceback
from typing import TYPE_CHECKING, Final

import structlog

from src.workers.base import PeriodicWorker

if TYPE_CHECKING:
    from collections.abc import Callable

    from redis.asyncio import Redis

    from src.api.services.audio_analysis.sweep import AudioAnalysisSweeper

__all__ = ["WORKER_NAME", "AudioAnalysisSweepError", "AudioAnalysisSweepWorker"]

logger = structlog.get_logger(__name__)

WORKER_NAME: Final = "audio_analysis_sweep"
"""Feeds the leader-lease key; keep it stable across releases."""


class AudioAnalysisSweepError(RuntimeError):
    """A sweep failed. Carries only the cause's *type*."""


class AudioAnalysisSweepWorker(PeriodicWorker):
    """Sweeps expired leases and stale queued jobs every interval."""

    def __init__(
        self,
        *,
        sweeper: AudioAnalysisSweeper,
        interval_seconds: float,
        drain_timeout_seconds: float = 30.0,
        redis_enabled: bool = False,
        redis_client_factory: Callable[[], Redis],
    ) -> None:
        super().__init__(
            name=WORKER_NAME,
            interval_seconds=interval_seconds,
            drain_timeout_seconds=drain_timeout_seconds,
            redis_enabled=redis_enabled,
            redis_client_factory=redis_client_factory,
        )
        self._sweeper = sweeper

    async def run_once(self) -> None:
        """One sweep.

        Raises:
            AudioAnalysisSweepError: The sweep failed.
        """
        try:
            await self._sweeper.sweep()
        except Exception as exc:  # the tick guard: re-raised below, minus the message
            logger.error(  # noqa: TRY400 - an exception message can quote user data
                "audio_analysis.sweep_failed",
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            raise AudioAnalysisSweepError(type(exc).__name__) from None
