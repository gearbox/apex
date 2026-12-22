"""Asking for an audio analysis, and reading the jobs and analyses back.

A request only queues: the analyzer process runs the job. It is explicit and **free**: nothing is
reserved, charged or refunded. The audio version is locked (track, then audio version, the
studio's order), and then:

* an active job of the same asset and kind answers with it (an idempotent repeat, ``200``);
* otherwise the limits are checked and a job is inserted (``202``). A race on the partial unique
  index (two audio versions of one asset) is caught in a savepoint and answered with the winner.

The one active job per asset and kind, and the per-user limits, are counted under the owner's
advisory lock so they are hard.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import structlog
from sqlalchemy.exc import IntegrityError

from src.api.schemas.studio_audio_analysis import AudioAnalysesOut, AudioAnalysisJobOut
from src.api.services.audio_analysis.views import audio_analysis_out, job_out
from src.core.enums import AudioAnalysisJobKind, AudioAnalysisSource
from src.core.library_ref import AssetRef
from src.db.integrity import violated_constraint
from src.db.repositories.audio_analysis_jobs import ACTIVE_JOB_INDEXES, AudioAnalysisJobRepository
from src.db.repositories.library_audio_analysis import LibraryAudioAnalysisRepository
from src.db.repositories.studio_audio_analysis import read_audio_analysis
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.errors import (
    AudioAnalysisJobNotFound,
    AudioAnalysisRateLimited,
    AudioTooLongForAnalysis,
    AudioVersionNotFound,
)
from src.studio.services.track_audio import lock_owned_audio

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.audio_analysis.events import AudioAnalysisEvents
    from src.db.models.library import AudioAnalysisJob

__all__ = ["AudioAnalysisLimits", "AudioAnalysisRequestService", "JobRequest"]

logger = structlog.get_logger(__name__)

_KIND: Final = AudioAnalysisJobKind.MUSICAL
_HOUR: Final = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class AudioAnalysisLimits:
    """The limits a request is checked against, as numbers (the service reads no settings)."""

    max_duration_seconds: int
    active_jobs_per_user: int
    jobs_per_user_per_hour: int


@dataclass(frozen=True, slots=True)
class JobRequest:
    """The job a request created, or returned; publish it after the commit."""

    row: AudioAnalysisJob
    created: bool
    """``False`` when the asset already had an active job: nothing was written."""

    @property
    def out(self) -> AudioAnalysisJobOut:
        return job_out(self.row)


class AudioAnalysisRequestService:
    """Request an analysis; read jobs and the analyses of an audio version."""

    def __init__(
        self, session: AsyncSession, *, limits: AudioAnalysisLimits, events: AudioAnalysisEvents
    ) -> None:
        self._session = session
        self._limits = limits
        self._events = events
        self._jobs = AudioAnalysisJobRepository(session)
        self._audio = StudioTrackAudioRepository(session)
        self._analyses = LibraryAudioAnalysisRepository(session)

    async def request(self, audio_id: UUID, user_id: UUID, product_id: str) -> JobRequest:
        """Queue an analysis of the audio version's file, or return the one already active.

        One transaction, the caller's: commit, then :meth:`publish`.

        Raises:
            AudioVersionNotFound: Not the caller's audio version.
            AudioTooLongForAnalysis: Longer than the limit.
            AudioAnalysisRateLimited: Too many active jobs (``detail.reason = "active"``) or too
                many created this hour (``"hourly"``).
        """
        # Track, then audio version: the studio's order. Serialises this with a delete and with
        # another request for the same audio version.
        await lock_owned_audio(self._session, audio_id, user_id, product_id)
        audio = await self._audio.get(audio_id, user_id=user_id, product_id=product_id)
        if audio is None:  # pragma: no cover - the audio lock rules out a concurrent delete
            raise AudioVersionNotFound
        asset = AssetRef(audio.source, audio.asset_id)

        active = await self._jobs.active_for_asset(
            asset, _KIND, user_id=user_id, product_id=product_id
        )
        if active is not None:
            return JobRequest(row=active, created=False)

        if audio.duration_ms > self._limits.max_duration_seconds * 1000:
            raise AudioTooLongForAnalysis({"max_seconds": self._limits.max_duration_seconds})
        await self._jobs.lock_owner_quota(user_id)
        await self._check_rate(user_id, product_id)

        try:
            async with self._session.begin_nested():
                job = await self._jobs.insert(
                    user_id=user_id,
                    product_id=product_id,
                    audio_version_id=audio_id,
                    asset=asset,
                    kind=_KIND,
                    duration_ms=audio.duration_ms,
                )
        except IntegrityError as exc:
            if violated_constraint(exc, ACTIVE_JOB_INDEXES) is None:
                raise
            winner = await self._jobs.active_for_asset(
                asset, _KIND, user_id=user_id, product_id=product_id
            )
            if winner is None:  # pragma: no cover - it finished within this very request
                raise
            return JobRequest(row=winner, created=False)
        logger.info("audio_analysis.requested", job_id=str(job.id), kind=_KIND.value)
        return JobRequest(row=job, created=True)

    async def publish(self, request: JobRequest) -> None:
        """Publish what ``request`` changed. Call strictly after the transaction committed."""
        if request.created:
            await self._events.job_updated(request.row)

    async def _check_rate(self, user_id: UUID, product_id: str) -> None:
        active = await self._jobs.count_active_for_user(user_id=user_id, product_id=product_id)
        if active >= self._limits.active_jobs_per_user:
            raise AudioAnalysisRateLimited(
                {"reason": "active", "limit": self._limits.active_jobs_per_user}
            )
        recent = await self._jobs.count_created_since(
            datetime.now(UTC) - _HOUR, user_id=user_id, product_id=product_id
        )
        if recent >= self._limits.jobs_per_user_per_hour:
            raise AudioAnalysisRateLimited(
                {"reason": "hourly", "limit": self._limits.jobs_per_user_per_hour}
            )

    # ----------------------------------------------------------------------------------------
    # Reads
    # ----------------------------------------------------------------------------------------

    async def get_job(self, job_id: UUID, user_id: UUID, product_id: str) -> AudioAnalysisJobOut:
        """One job of the caller's.

        Raises:
            AudioAnalysisJobNotFound: Unknown, or another user's or product's.
        """
        job = await self._jobs.get_for_user(job_id, user_id=user_id, product_id=product_id)
        if job is None:
            raise AudioAnalysisJobNotFound
        return job_out(job)

    async def list_analyses(
        self, audio_id: UUID, user_id: UUID, product_id: str
    ) -> AudioAnalysesOut:
        """Every analysis of the audio version's file, the one in effect, and the latest job.

        Raises:
            AudioVersionNotFound: Not the caller's audio version.
        """
        audio = await self._audio.get(audio_id, user_id=user_id, product_id=product_id)
        if audio is None:
            raise AudioVersionNotFound
        asset = AssetRef(audio.source, audio.asset_id)
        _, effective = await read_audio_analysis(self._session, audio_id, user_id, product_id)
        rows = await self._analyses.list_for_asset(asset)
        latest = await self._jobs.latest_for_asset(
            asset, _KIND, user_id=user_id, product_id=product_id
        )
        return AudioAnalysesOut(
            selected_source=(
                AudioAnalysisSource(audio.analysis_source)
                if audio.analysis_source is not None
                else None
            ),
            effective=audio_analysis_out(effective) if effective is not None else None,
            analyses=[audio_analysis_out(row) for row in rows],
            latest_job=job_out(latest) if latest is not None else None,
        )
