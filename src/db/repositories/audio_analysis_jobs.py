"""Repository for audio-analysis jobs.

Conventions (those of ``studio_final_cuts.py``): every owner-facing query filters ``product_id``
**and** ``user_id``, so a foreign or cross-product id is "not found"; writes are Core
``insert/update … RETURNING`` and nothing here flushes or commits.

The analyzer's transitions are guarded ``UPDATE … WHERE status = 'running' AND lease_token =
<claimed>``: every claim writes a new token, so an analyzer whose lease ran out and whose job was
claimed again matches nothing and writes nothing. The sweeps are guarded the same way
(``WHERE status = … AND lease_expires_at < now()``) and return the rows they changed, so two
sweeps at once change each row once and the caller publishes exactly what it changed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.enums import AudioAnalysisErrorCode, AudioAnalysisJobKind, AudioAnalysisJobStatus
from src.core.library_ref import LibraryAssetSource
from src.core.uid import new_id
from src.db.models.library import AudioAnalysisJob

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from uuid import UUID

    from sqlalchemy import ColumnElement, Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.core.library_ref import AssetRef

__all__ = [
    "ACTIVE_JOB_INDEXES",
    "AUDIO_ANALYSIS_QUOTA_LOCK_NAMESPACE",
    "AudioAnalysisJobRepository",
    "ExpiredJobs",
]

AUDIO_ANALYSIS_QUOTA_LOCK_NAMESPACE: Final = 0x41_4E_41
"""Advisory-lock namespace of the per-user job limits."""

ACTIVE_JOB_INDEXES: Final = frozenset(
    {"uq_audio_analysis_jobs_active_upload", "uq_audio_analysis_jobs_active_output"}
)
"""The partial unique indexes behind "one active job per asset and kind"."""

_FRESH: Final[Mapping[str, Any]] = {"populate_existing": True}
_ACTIVE: Final = tuple(status.value for status in AudioAnalysisJobStatus.active())
_SWEEP_BATCH: Final = 50


@dataclass(frozen=True, slots=True)
class ExpiredJobs:
    """What a sweep of expired leases did."""

    requeued: Sequence[AudioAnalysisJob]
    failed: Sequence[AudioAnalysisJob]


def _asset_is(asset: AssetRef) -> ColumnElement[bool]:
    column = (
        AudioAnalysisJob.upload_id
        if asset.source is LibraryAssetSource.UPLOAD
        else AudioAnalysisJob.output_id
    )
    return column == asset.asset_id


class AudioAnalysisJobRepository:
    """Data access for ``audio_analysis_jobs``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # -- the request side ------------------------------------------------------------------------

    async def lock_owner_quota(self, user_id: UUID) -> None:
        """Serialise one user's requests (the limits are counted under it)."""
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:ns, hashtext(:uid))"),
            {"ns": AUDIO_ANALYSIS_QUOTA_LOCK_NAMESPACE, "uid": str(user_id)},
        )

    async def insert(
        self,
        *,
        user_id: UUID,
        product_id: str,
        audio_version_id: UUID,
        asset: AssetRef,
        kind: AudioAnalysisJobKind,
        duration_ms: int,
    ) -> AudioAnalysisJob:
        """Insert a queued job.

        Raises:
            sqlalchemy.exc.IntegrityError: The asset or audio version is gone, or another database
                constraint is violated. Callers serialize owner requests with
                :meth:`lock_owner_quota`; the partial unique indexes remain a backstop.
        """
        asset_column = "upload_id" if asset.source is LibraryAssetSource.UPLOAD else "output_id"
        result = await self._session.execute(
            pg_insert(AudioAnalysisJob)
            .values(
                id=new_id(),
                user_id=user_id,
                product_id=product_id,
                audio_version_id=audio_version_id,
                kind=kind.value,
                duration_ms=duration_ms,
                status=AudioAnalysisJobStatus.QUEUED.value,
                **{asset_column: asset.asset_id},
            )
            .returning(AudioAnalysisJob),
            execution_options=_FRESH,
        )
        return result.scalar_one()

    async def get_for_user(
        self, job_id: UUID, *, user_id: UUID, product_id: str
    ) -> AudioAnalysisJob | None:
        result = await self._session.execute(
            select(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id == job_id,
                AudioAnalysisJob.user_id == user_id,
                AudioAnalysisJob.product_id == product_id,
            )
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def active_for_asset(
        self, asset: AssetRef, kind: AudioAnalysisJobKind, *, user_id: UUID, product_id: str
    ) -> AudioAnalysisJob | None:
        """The queued or running job of this asset and kind (there is at most one)."""
        result = await self._session.execute(
            select(AudioAnalysisJob)
            .where(
                _asset_is(asset),
                AudioAnalysisJob.kind == kind.value,
                AudioAnalysisJob.user_id == user_id,
                AudioAnalysisJob.product_id == product_id,
                AudioAnalysisJob.status.in_(_ACTIVE),
            )
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def latest_for_asset(
        self, asset: AssetRef, kind: AudioAnalysisJobKind, *, user_id: UUID, product_id: str
    ) -> AudioAnalysisJob | None:
        """The newest job of this asset and kind, whatever its status."""
        result = await self._session.execute(
            select(AudioAnalysisJob)
            .where(
                _asset_is(asset),
                AudioAnalysisJob.kind == kind.value,
                AudioAnalysisJob.user_id == user_id,
                AudioAnalysisJob.product_id == product_id,
            )
            .order_by(AudioAnalysisJob.created_at.desc(), AudioAnalysisJob.id.desc())
            .limit(1)
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def count_active_for_user(self, *, user_id: UUID, product_id: str) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.user_id == user_id,
                AudioAnalysisJob.product_id == product_id,
                AudioAnalysisJob.status.in_(_ACTIVE),
            )
        )
        return result.scalar_one()

    async def count_created_within(
        self, window: timedelta, *, user_id: UUID, product_id: str
    ) -> int:
        """Count jobs created in ``window`` according to the database clock."""
        result = await self._session.execute(
            select(func.count())
            .select_from(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.user_id == user_id,
                AudioAnalysisJob.product_id == product_id,
                AudioAnalysisJob.created_at >= func.now() - window,
            )
        )
        return result.scalar_one()

    # -- the analyzer (all owners) ---------------------------------------------------------------

    async def claim_next(
        self, *, kind: AudioAnalysisJobKind, lease_seconds: int
    ) -> AudioAnalysisJob | None:
        """Lease the oldest queued job of ``kind`` (``FOR UPDATE SKIP LOCKED``), or ``None``."""
        oldest = (
            select(AudioAnalysisJob.id)
            .where(
                AudioAnalysisJob.status == AudioAnalysisJobStatus.QUEUED.value,
                AudioAnalysisJob.kind == kind.value,
            )
            .order_by(AudioAnalysisJob.created_at, AudioAnalysisJob.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        job_id = (await self._session.execute(oldest)).scalar_one_or_none()
        if job_id is None:
            return None
        result = await self._session.execute(
            update(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id == job_id,
                AudioAnalysisJob.status == AudioAnalysisJobStatus.QUEUED.value,
            )
            .values(
                status=AudioAnalysisJobStatus.RUNNING.value,
                attempts=AudioAnalysisJob.attempts + 1,
                lease_token=new_id(),
                lease_expires_at=func.now() + timedelta(seconds=lease_seconds),
                started_at=func.now(),
                updated_at=func.now(),
            )
            .returning(AudioAnalysisJob),
            execution_options=_FRESH,
        )
        return result.scalar_one_or_none()

    async def lock_claimed(self, job_id: UUID, lease_token: UUID) -> AudioAnalysisJob | None:
        """``SELECT … FOR UPDATE`` the job if it is still the claimer's."""
        result = await self._session.execute(
            select(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id == job_id,
                AudioAnalysisJob.status == AudioAnalysisJobStatus.RUNNING.value,
                AudioAnalysisJob.lease_token == lease_token,
            )
            .with_for_update()
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def complete(
        self, job_id: UUID, lease_token: UUID, *, analysis_id: UUID, analyzer: str
    ) -> AudioAnalysisJob | None:
        """``running -> succeeded`` with the analysis it stored; ``None`` when the claim is lost."""
        result = await self._session.execute(
            update(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id == job_id,
                AudioAnalysisJob.status == AudioAnalysisJobStatus.RUNNING.value,
                AudioAnalysisJob.lease_token == lease_token,
            )
            .values(
                status=AudioAnalysisJobStatus.SUCCEEDED.value,
                analysis_id=analysis_id,
                analyzer=analyzer,
                lease_token=None,
                lease_expires_at=None,
                finished_at=func.now(),
                updated_at=func.now(),
            )
            .returning(AudioAnalysisJob),
            execution_options=_FRESH,
        )
        return result.scalar_one_or_none()

    async def fail_running(
        self, job_id: UUID, lease_token: UUID, *, error_code: AudioAnalysisErrorCode
    ) -> AudioAnalysisJob | None:
        """``running -> failed``; ``None`` when the claim is no longer this one."""
        result = await self._session.execute(
            update(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id == job_id,
                AudioAnalysisJob.status == AudioAnalysisJobStatus.RUNNING.value,
                AudioAnalysisJob.lease_token == lease_token,
            )
            .values(
                status=AudioAnalysisJobStatus.FAILED.value,
                error_code=error_code.value,
                lease_token=None,
                lease_expires_at=None,
                finished_at=func.now(),
                updated_at=func.now(),
            )
            .returning(AudioAnalysisJob),
            execution_options=_FRESH,
        )
        return result.scalar_one_or_none()

    # -- the sweeps (all owners) -----------------------------------------------------------------

    async def requeue_or_fail_expired(self, *, max_attempts: int) -> ExpiredJobs:
        """Take back the jobs whose lease ran out: queue them again, or fail them after
        ``max_attempts`` claims (``attempts_exhausted``)."""
        expired = (
            AudioAnalysisJob.status == AudioAnalysisJobStatus.RUNNING.value,
            AudioAnalysisJob.lease_expires_at < func.now(),
        )

        def candidates(*conditions: ColumnElement[bool]) -> Select[UUID]:
            return (
                select(AudioAnalysisJob.id)
                .where(*expired, *conditions)
                .order_by(AudioAnalysisJob.created_at, AudioAnalysisJob.id)
                .limit(_SWEEP_BATCH)
                .with_for_update(skip_locked=True)
            )

        requeued = await self._session.execute(
            update(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id.in_(candidates(AudioAnalysisJob.attempts < max_attempts)),
                *expired,
            )
            .values(
                status=AudioAnalysisJobStatus.QUEUED.value,
                lease_token=None,
                lease_expires_at=None,
                updated_at=func.now(),
            )
            .returning(AudioAnalysisJob),
            execution_options=_FRESH,
        )
        failed = await self._session.execute(
            update(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id.in_(candidates(AudioAnalysisJob.attempts >= max_attempts)),
                *expired,
            )
            .values(
                status=AudioAnalysisJobStatus.FAILED.value,
                error_code=AudioAnalysisErrorCode.ATTEMPTS_EXHAUSTED.value,
                lease_token=None,
                lease_expires_at=None,
                finished_at=func.now(),
                updated_at=func.now(),
            )
            .returning(AudioAnalysisJob),
            execution_options=_FRESH,
        )
        return ExpiredJobs(requeued=requeued.scalars().all(), failed=failed.scalars().all())

    async def fail_stale_queued(self, *, older_than_seconds: int) -> Sequence[AudioAnalysisJob]:
        """Fail the jobs that have waited in the queue longer than ``older_than_seconds``
        (``analyzer_unavailable``: nothing took them).

        The wait is counted from when the job last entered the queue (``updated_at``: its
        creation, or the sweep that queued it again).
        """
        stale = (
            select(AudioAnalysisJob.id)
            .where(
                AudioAnalysisJob.status == AudioAnalysisJobStatus.QUEUED.value,
                AudioAnalysisJob.updated_at < func.now() - timedelta(seconds=older_than_seconds),
            )
            .order_by(AudioAnalysisJob.created_at, AudioAnalysisJob.id)
            .limit(_SWEEP_BATCH)
            .with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            update(AudioAnalysisJob)
            .where(
                AudioAnalysisJob.id.in_(stale),
                AudioAnalysisJob.status == AudioAnalysisJobStatus.QUEUED.value,
            )
            .values(
                status=AudioAnalysisJobStatus.FAILED.value,
                error_code=AudioAnalysisErrorCode.ANALYZER_UNAVAILABLE.value,
                finished_at=func.now(),
                updated_at=func.now(),
            )
            .returning(AudioAnalysisJob),
            execution_options=_FRESH,
        )
        return result.scalars().all()
