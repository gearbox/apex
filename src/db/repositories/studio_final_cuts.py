"""Repository for studio final cuts.

Conventions (those of ``studio_takes.py``): every owner-facing query filters ``product_id`` **and**
``user_id``, so a foreign or cross-product id is "not found"; writes are Core
``insert/update/delete … RETURNING`` and nothing here flushes or commits.

The worker's transitions are guarded ``UPDATE … WHERE status = 'running' AND lease_token =
<claimed>``: every claim writes a new token, so a worker whose lease ran out and whose cut was
claimed again matches nothing and writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import and_, delete, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.enums import StudioFinalCutErrorCode, StudioFinalCutStatus
from src.core.uid import new_id
from src.db.models.storage import UserImage
from src.db.models.studio import StudioFinalCut, StudioFinalCutRequest, StudioTrackAudio

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "FINAL_CUT_QUOTA_LOCK_NAMESPACE",
    "ExpiredCuts",
    "StudioFinalCutRepository",
    "StudioFinalCutRequestRepository",
]

FINAL_CUT_QUOTA_LOCK_NAMESPACE: Final = 0x57_0F_C7
"""Advisory-lock namespace of the per-user in-flight final-cut cap."""

_FRESH: Final[Mapping[str, Any]] = {"populate_existing": True}
_IN_FLIGHT: Final = tuple(status.value for status in StudioFinalCutStatus.in_flight())
_EXPIRED_BATCH: Final = 20


@dataclass(frozen=True, slots=True)
class ExpiredCuts:
    """What a sweep of expired leases did: the failed ones still need their refund."""

    requeued: Sequence[StudioFinalCut]
    failed: Sequence[StudioFinalCut]


class StudioFinalCutRepository:
    """Data access for ``studio_final_cuts``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _owned(cut_id: UUID, user_id: UUID, product_id: str) -> tuple[Any, ...]:
        return (
            StudioFinalCut.id == cut_id,
            StudioFinalCut.user_id == user_id,
            StudioFinalCut.product_id == product_id,
        )

    # -- the request side ------------------------------------------------------------------------

    async def lock_owner_quota(self, user_id: UUID) -> None:
        """Serialise one user's requests (the in-flight cap is counted under it)."""
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:ns, hashtext(:uid))"),
            {"ns": FINAL_CUT_QUOTA_LOCK_NAMESPACE, "uid": str(user_id)},
        )

    async def insert(
        self,
        *,
        cut_id: UUID,
        user_id: UUID,
        product_id: str,
        audio_version_id: UUID,
        storyboard_id: UUID,
        resolution: str,
        width: int,
        height: int,
        fps: int,
        duration_ms: int,
        encoder_version: int,
        audio_upload_id: UUID,
        plan: list[dict[str, Any]],
        plan_hash: str,
        price_tokens: int,
    ) -> StudioFinalCut:
        """Insert a queued cut.

        Raises:
            sqlalchemy.exc.IntegrityError: The audio version or storyboard is gone; call inside
                ``session.begin_nested()``.
        """
        result = await self._session.execute(
            pg_insert(StudioFinalCut)
            .values(
                id=cut_id,
                user_id=user_id,
                product_id=product_id,
                audio_version_id=audio_version_id,
                storyboard_id=storyboard_id,
                status=StudioFinalCutStatus.QUEUED.value,
                resolution=resolution,
                width=width,
                height=height,
                fps=fps,
                duration_ms=duration_ms,
                encoder_version=encoder_version,
                audio_upload_id=audio_upload_id,
                plan=plan,
                plan_hash=plan_hash,
                price_tokens=price_tokens,
            )
            .returning(StudioFinalCut),
            execution_options=_FRESH,
        )
        return result.scalar_one()

    async def set_billing_account(self, cut_id: UUID, billing_account_id: UUID) -> StudioFinalCut:
        """Record who was charged (in the transaction that inserted the row)."""
        result = await self._session.execute(
            update(StudioFinalCut)
            .where(StudioFinalCut.id == cut_id)
            .values(billing_account_id=billing_account_id)
            .returning(StudioFinalCut),
            execution_options=_FRESH,
        )
        return result.scalar_one()

    async def get(self, cut_id: UUID, *, user_id: UUID, product_id: str) -> StudioFinalCut | None:
        result = await self._session.execute(
            select(StudioFinalCut)
            .where(*self._owned(cut_id, user_id, product_id))
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def lock(self, cut_id: UUID, *, user_id: UUID, product_id: str) -> StudioFinalCut | None:
        """``SELECT … FOR UPDATE`` a cut (the only lock a delete takes)."""
        result = await self._session.execute(
            select(StudioFinalCut)
            .where(*self._owned(cut_id, user_id, product_id))
            .with_for_update()
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def find_reusable(
        self, audio_version_id: UUID, plan_hash: str, *, user_id: UUID, product_id: str
    ) -> StudioFinalCut | None:
        """The newest cut of this audio with this plan that is on its way, or finished with its
        video still there."""
        video_present = exists(
            select(UserImage.id).where(
                UserImage.id == StudioFinalCut.video_upload_id,
                UserImage.user_id == user_id,
                UserImage.product_id == product_id,
            )
        )
        result = await self._session.execute(
            select(StudioFinalCut)
            .where(
                StudioFinalCut.audio_version_id == audio_version_id,
                StudioFinalCut.user_id == user_id,
                StudioFinalCut.product_id == product_id,
                StudioFinalCut.plan_hash == plan_hash,
                or_(
                    StudioFinalCut.status.in_(_IN_FLIGHT),
                    and_(
                        StudioFinalCut.status == StudioFinalCutStatus.COMPLETED.value,
                        video_present,
                    ),
                ),
            )
            .order_by(StudioFinalCut.created_at.desc(), StudioFinalCut.id.desc())
            .limit(1)
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def list_for_audio(
        self, audio_version_id: UUID, *, user_id: UUID, product_id: str
    ) -> Sequence[StudioFinalCut]:
        """Newest first; the per-audio cap bounds the list."""
        result = await self._session.execute(
            select(StudioFinalCut)
            .where(
                StudioFinalCut.audio_version_id == audio_version_id,
                StudioFinalCut.user_id == user_id,
                StudioFinalCut.product_id == product_id,
            )
            .order_by(StudioFinalCut.created_at.desc(), StudioFinalCut.id.desc())
            .execution_options(**_FRESH)
        )
        return result.scalars().all()

    async def count_in_flight_for_owner(self, *, user_id: UUID, product_id: str) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioFinalCut)
            .where(
                StudioFinalCut.user_id == user_id,
                StudioFinalCut.product_id == product_id,
                StudioFinalCut.status.in_(_IN_FLIGHT),
            )
        )
        return result.scalar_one()

    async def count_for_audio(
        self, audio_version_id: UUID, *, user_id: UUID, product_id: str
    ) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioFinalCut)
            .where(
                StudioFinalCut.audio_version_id == audio_version_id,
                StudioFinalCut.user_id == user_id,
                StudioFinalCut.product_id == product_id,
            )
        )
        return result.scalar_one()

    async def delete(self, cut_id: UUID, *, user_id: UUID, product_id: str) -> bool:
        """Delete a cut row (the caller releases its hold in the same transaction)."""
        result = await self._session.execute(
            delete(StudioFinalCut)
            .where(*self._owned(cut_id, user_id, product_id))
            .returning(StudioFinalCut.id)
        )
        return result.scalar_one_or_none() is not None

    # -- the deletion guards ----------------------------------------------------------------------

    async def has_in_flight_for_audio(
        self, audio_version_id: UUID, *, user_id: UUID, product_id: str
    ) -> bool:
        result = await self._session.execute(
            select(
                exists().where(
                    StudioFinalCut.audio_version_id == audio_version_id,
                    StudioFinalCut.user_id == user_id,
                    StudioFinalCut.product_id == product_id,
                    StudioFinalCut.status.in_(_IN_FLIGHT),
                )
            )
        )
        return bool(result.scalar_one())

    async def has_in_flight_for_track(
        self, track_id: UUID, *, user_id: UUID, product_id: str
    ) -> bool:
        result = await self._session.execute(
            select(
                exists(
                    select(StudioFinalCut.id)
                    .join(StudioTrackAudio, StudioTrackAudio.id == StudioFinalCut.audio_version_id)
                    .where(
                        StudioTrackAudio.track_id == track_id,
                        StudioFinalCut.user_id == user_id,
                        StudioFinalCut.product_id == product_id,
                        StudioFinalCut.status.in_(_IN_FLIGHT),
                    )
                )
            )
        )
        return bool(result.scalar_one())

    async def hold_ids_of_audio(
        self, audio_version_id: UUID, *, user_id: UUID, product_id: str
    ) -> list[UUID]:
        """The holds the audio's cuts took (collected before the cascade, released after it)."""
        result = await self._session.execute(
            select(StudioFinalCut.hold_id)
            .where(
                StudioFinalCut.audio_version_id == audio_version_id,
                StudioFinalCut.user_id == user_id,
                StudioFinalCut.product_id == product_id,
                StudioFinalCut.hold_id.is_not(None),
            )
            .order_by(StudioFinalCut.id)
        )
        return [hold_id for hold_id in result.scalars().all() if hold_id is not None]

    async def hold_ids_of_track(
        self, track_id: UUID, *, user_id: UUID, product_id: str
    ) -> list[UUID]:
        result = await self._session.execute(
            select(StudioFinalCut.hold_id)
            .join(StudioTrackAudio, StudioTrackAudio.id == StudioFinalCut.audio_version_id)
            .where(
                StudioTrackAudio.track_id == track_id,
                StudioFinalCut.user_id == user_id,
                StudioFinalCut.product_id == product_id,
                StudioFinalCut.hold_id.is_not(None),
            )
            .order_by(StudioFinalCut.id)
        )
        return [hold_id for hold_id in result.scalars().all() if hold_id is not None]

    # -- the worker (all owners) ------------------------------------------------------------------

    async def requeue_or_fail_expired(self, *, max_attempts: int) -> ExpiredCuts:
        """Take back the cuts whose lease ran out: queue them again, or fail them after
        ``max_attempts`` claims (``assembly_timeout``; the caller refunds in this transaction)."""
        expired = await self._session.execute(
            select(StudioFinalCut.id, StudioFinalCut.attempts)
            .where(
                StudioFinalCut.status == StudioFinalCutStatus.RUNNING.value,
                StudioFinalCut.lease_expires_at < func.now(),
            )
            .order_by(StudioFinalCut.created_at, StudioFinalCut.id)
            .limit(_EXPIRED_BATCH)
            .with_for_update(skip_locked=True)
        )
        rows = expired.all()
        again = [row.id for row in rows if row.attempts < max_attempts]
        spent = [row.id for row in rows if row.attempts >= max_attempts]
        requeued: Sequence[StudioFinalCut] = ()
        failed: Sequence[StudioFinalCut] = ()
        if again:
            result = await self._session.execute(
                update(StudioFinalCut)
                .where(
                    StudioFinalCut.id.in_(again),
                    StudioFinalCut.status == StudioFinalCutStatus.RUNNING.value,
                )
                .values(
                    status=StudioFinalCutStatus.QUEUED.value,
                    lease_token=None,
                    lease_expires_at=None,
                    updated_at=func.now(),
                )
                .returning(StudioFinalCut),
                execution_options=_FRESH,
            )
            requeued = result.scalars().all()
        if spent:
            result = await self._session.execute(
                update(StudioFinalCut)
                .where(
                    StudioFinalCut.id.in_(spent),
                    StudioFinalCut.status == StudioFinalCutStatus.RUNNING.value,
                )
                .values(
                    status=StudioFinalCutStatus.FAILED.value,
                    error_code=StudioFinalCutErrorCode.ASSEMBLY_TIMEOUT.value,
                    lease_token=None,
                    lease_expires_at=None,
                    completed_at=func.now(),
                    updated_at=func.now(),
                )
                .returning(StudioFinalCut),
                execution_options=_FRESH,
            )
            failed = result.scalars().all()
        return ExpiredCuts(requeued=requeued, failed=failed)

    async def claim_next(self, *, lease_seconds: int) -> StudioFinalCut | None:
        """Lease the oldest queued cut (``FOR UPDATE SKIP LOCKED``), or ``None``."""
        oldest = (
            select(StudioFinalCut.id)
            .where(StudioFinalCut.status == StudioFinalCutStatus.QUEUED.value)
            .order_by(StudioFinalCut.created_at, StudioFinalCut.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        cut_id = (await self._session.execute(oldest)).scalar_one_or_none()
        if cut_id is None:
            return None
        result = await self._session.execute(
            update(StudioFinalCut)
            .where(
                StudioFinalCut.id == cut_id,
                StudioFinalCut.status == StudioFinalCutStatus.QUEUED.value,
            )
            .values(
                status=StudioFinalCutStatus.RUNNING.value,
                attempts=StudioFinalCut.attempts + 1,
                lease_token=new_id(),
                lease_expires_at=func.now() + timedelta(seconds=lease_seconds),
                started_at=func.now(),
                updated_at=func.now(),
            )
            .returning(StudioFinalCut),
            execution_options=_FRESH,
        )
        return result.scalar_one_or_none()

    async def lock_claimed(self, cut_id: UUID, lease_token: UUID) -> StudioFinalCut | None:
        """``SELECT … FOR UPDATE`` the cut if it is still the claimer's."""
        result = await self._session.execute(
            select(StudioFinalCut)
            .where(
                StudioFinalCut.id == cut_id,
                StudioFinalCut.status == StudioFinalCutStatus.RUNNING.value,
                StudioFinalCut.lease_token == lease_token,
            )
            .with_for_update()
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def complete(
        self, cut_id: UUID, lease_token: UUID, *, video_upload_id: UUID, hold_id: UUID
    ) -> StudioFinalCut | None:
        """``running -> completed``; ``None`` when the claim is no longer this one."""
        result = await self._session.execute(
            update(StudioFinalCut)
            .where(
                StudioFinalCut.id == cut_id,
                StudioFinalCut.status == StudioFinalCutStatus.RUNNING.value,
                StudioFinalCut.lease_token == lease_token,
            )
            .values(
                status=StudioFinalCutStatus.COMPLETED.value,
                video_upload_id=video_upload_id,
                hold_id=hold_id,
                lease_token=None,
                lease_expires_at=None,
                completed_at=func.now(),
                updated_at=func.now(),
            )
            .returning(StudioFinalCut),
            execution_options=_FRESH,
        )
        return result.scalar_one_or_none()

    async def fail_running(
        self, cut_id: UUID, lease_token: UUID, *, error_code: StudioFinalCutErrorCode
    ) -> StudioFinalCut | None:
        """``running -> failed``; ``None`` when the claim is no longer this one (no refund then)."""
        result = await self._session.execute(
            update(StudioFinalCut)
            .where(
                StudioFinalCut.id == cut_id,
                StudioFinalCut.status == StudioFinalCutStatus.RUNNING.value,
                StudioFinalCut.lease_token == lease_token,
            )
            .values(
                status=StudioFinalCutStatus.FAILED.value,
                error_code=error_code.value,
                lease_token=None,
                lease_expires_at=None,
                completed_at=func.now(),
                updated_at=func.now(),
            )
            .returning(StudioFinalCut),
            execution_options=_FRESH,
        )
        return result.scalar_one_or_none()


class StudioFinalCutRequestRepository:
    """Record and replay request keys independently of the cut's current plan."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(
        self,
        *,
        user_id: UUID,
        product_id: str,
        idempotency_key: str,
        request_hash: str,
        final_cut_id: UUID,
    ) -> None:
        """Reserve one accepted key for the cut; call inside a savepoint."""
        await self._session.execute(
            pg_insert(StudioFinalCutRequest).values(
                id=new_id(),
                user_id=user_id,
                product_id=product_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                final_cut_id=final_cut_id,
            )
        )

    async def find(
        self, *, user_id: UUID, product_id: str, idempotency_key: str
    ) -> tuple[str, StudioFinalCut] | None:
        """Look up a key and its fresh cut row in one query."""
        result = await self._session.execute(
            select(StudioFinalCutRequest.request_hash, StudioFinalCut)
            .join(StudioFinalCut, StudioFinalCut.id == StudioFinalCutRequest.final_cut_id)
            .where(
                StudioFinalCutRequest.user_id == user_id,
                StudioFinalCutRequest.product_id == product_id,
                StudioFinalCutRequest.idempotency_key == idempotency_key,
                StudioFinalCut.user_id == user_id,
                StudioFinalCut.product_id == product_id,
            )
            .execution_options(**_FRESH)
        )
        row = result.one_or_none()
        return None if row is None else (row[0], row[1])
