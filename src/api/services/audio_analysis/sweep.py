"""Audio analysis sweeps, run in the API process so they work even when no analyzer is up.

* A **running** job whose lease expired goes back to ``queued`` (its lease cleared) while
  ``attempts`` are below the maximum, else it fails ``attempts_exhausted``: an analysis the
  kernel killed for memory therefore retries once and then stops.
* A job **queued** for longer than the queue timeout fails ``analyzer_unavailable``: nothing took
  it.

Each transition is a guarded ``UPDATE`` that returns the rows it changed, so two sweeps at once
change each row once. Events are published after the commit, for exactly those rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from src.db.repositories.audio_analysis_jobs import AudioAnalysisJobRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.audio_analysis.events import AudioAnalysisEvents
    from src.core.config import Settings

__all__ = ["AudioAnalysisSweeper", "SweepSettings"]

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class SweepSettings:
    """The numbers a sweep needs."""

    max_attempts: int
    queue_timeout_seconds: int

    @classmethod
    def from_settings(cls, settings: Settings) -> SweepSettings:
        return cls(
            max_attempts=settings.audio_analysis_max_attempts,
            queue_timeout_seconds=settings.audio_analysis_queue_timeout_seconds,
        )


class AudioAnalysisSweeper:
    """One sweep of the whole queue, safe to run in several processes at once."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        events: AudioAnalysisEvents,
        settings: SweepSettings,
    ) -> None:
        self._sessions = sessions
        self._events = events
        self._settings = settings

    async def sweep(self) -> int:
        """Take back expired leases and fail stale queued jobs; how many rows changed."""
        async with self._sessions() as session:
            jobs = AudioAnalysisJobRepository(session)
            expired = await jobs.requeue_or_fail_expired(max_attempts=self._settings.max_attempts)
            stale = await jobs.fail_stale_queued(
                older_than_seconds=self._settings.queue_timeout_seconds
            )
            await session.commit()
        for row in expired.requeued:
            logger.warning("audio_analysis.requeued", job_id=str(row.id), attempts=row.attempts)
            await self._events.job_updated(row)
        for row in (*expired.failed, *stale):
            logger.warning(
                "audio_analysis.failed",
                job_id=str(row.id),
                kind=row.kind,
                error_code=row.error_code,
                attempts=row.attempts,
            )
            await self._events.job_updated(row)
        return len(expired.requeued) + len(expired.failed) + len(stale)
