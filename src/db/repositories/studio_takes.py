"""Repositories for the studio's shot takes and picks (S4b).

Conventions (those of ``studio.py``): every query filters ``product_id`` **and** ``user_id`` (the
row's own scope), so a foreign or cross-product id is "not found"; writes are Core
``insert/update/delete … RETURNING`` and nothing here flushes or commits.

A take owns three states only (``queued``, ``submitted``, ``failed``); everything after
``submitted`` is the job's own status, so the reads here **join** ``generation_jobs`` and
``generation_outputs`` and never copy it. The submitter's transitions are guarded
``UPDATE … WHERE status = 'queued' AND attempts = <claimed>``: ``attempts`` is the claim generation
(every claim bumps it), so a worker whose lease ran out and whose take was claimed again finds its
guard false and writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import and_, delete, exists, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.enums import JobStatus, StudioTakeStatus
from src.core.uid import new_id
from src.db.models.library import LibraryAssetHold
from src.db.models.storage import GenerationJob, GenerationOutput
from src.db.models.studio import (
    TAKE_REQUEST_USER_IDEMPOTENCY,
    StudioShotPick,
    StudioShotTake,
    StudioTakeRequest,
    StudioTrackAudio,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

__all__ = [
    "TAKE_QUOTA_LOCK_NAMESPACE",
    "ClaimedTake",
    "StudioShotPickRepository",
    "StudioTakeRepository",
    "StudioTakeRequestRepository",
    "TakeRequestRow",
    "TakeRow",
]

_FRESH: Final[Mapping[str, Any]] = {"populate_existing": True}
_TAKE_CLAIM_LOCK_NAMESPACE: Final = 0x57_0E_AA
"""Advisory-lock namespace of the submitter's claim. Its own: nothing else takes it, so it joins
no lock cycle; it serializes two claimers so the per-user cap cannot be over-claimed."""
TAKE_QUOTA_LOCK_NAMESPACE: Final = 0x57_0E_AB
"""Advisory-lock namespace of the per-user queued-take quota."""
_IN_FLIGHT_JOB_STATUSES: Final = tuple(status.value for status in JobStatus.in_flight())
_IN_FLIGHT_SQL: Final = ", ".join(f"'{status}'" for status in _IN_FLIGHT_JOB_STATUSES)


def in_flight_predicate() -> ColumnElement[bool]:
    """A take that is waiting to be sent or whose job is still working (needs the job joined).

    ``queued``, or ``submitted`` with a job that is neither completed nor failed. A ``submitted``
    take whose job was deleted (``job_id`` NULL) is **not** in flight.
    """
    return or_(
        StudioShotTake.status == StudioTakeStatus.QUEUED.value,
        and_(
            StudioShotTake.status == StudioTakeStatus.SUBMITTED.value,
            GenerationJob.status.in_(_IN_FLIGHT_JOB_STATUSES),
        ),
    )


@dataclass(frozen=True, slots=True)
class TakeRow:
    """A take with what the join to its job and output says (one statement, no copies)."""

    take: StudioShotTake
    job_status: str | None
    """The job's own status; ``None`` before the take is sent, or after its job was deleted."""
    job_is_deleted: bool
    hidden_from_library: bool
    output_id: UUID | None
    """The job's video output, ``None`` until the job completes (or after the output is gone)."""
    output_expired: bool
    """The output's retention clock ran out and nothing holds it."""


@dataclass(frozen=True, slots=True)
class ClaimedTake:
    """A take the submitter leased, copied out of the claim's transaction."""

    id: UUID
    user_id: UUID
    product_id: str
    audio_version_id: UUID
    shot_id: UUID
    attempts: int
    """The claim generation: the guard of every later write of this claim."""
    was_leased: bool
    """The previous claimer died holding it (its lease ran out instead of being released)."""
    mode: str
    prompt: str
    duration_s: int
    resolution: str
    aspect_ratio: str
    reference_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class TakeRequestRow:
    """The persisted request identity used to validate and replay a render key."""

    id: UUID
    product_id: str
    request_hash: str


class StudioTakeRequestRepository:
    """Claim and read render-request idempotency records."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim(
        self,
        user_id: UUID,
        product_id: str,
        key: str,
        request_hash: str,
        storyboard_id: UUID | None,
    ) -> UUID | None:
        """Insert the key once; ``None`` means an earlier transaction owns it.

        PostgreSQL waits for an uncommitted conflicting unique-index entry before deciding whether
        this insert wins. On conflict, a following READ COMMITTED lookup sees the committed row.
        """
        result = await self._session.execute(
            pg_insert(StudioTakeRequest)
            .values(
                id=new_id(),
                user_id=user_id,
                product_id=product_id,
                idempotency_key=key,
                request_hash=request_hash,
                storyboard_id=storyboard_id,
            )
            .on_conflict_do_nothing(constraint=TAKE_REQUEST_USER_IDEMPOTENCY)
            .returning(StudioTakeRequest.id)
        )
        return result.scalar_one_or_none()

    async def get_by_key(self, user_id: UUID, key: str) -> TakeRequestRow | None:
        result = await self._session.execute(
            select(
                StudioTakeRequest.id,
                StudioTakeRequest.product_id,
                StudioTakeRequest.request_hash,
            ).where(
                StudioTakeRequest.user_id == user_id,
                StudioTakeRequest.idempotency_key == key,
            )
        )
        row = result.one_or_none()
        return None if row is None else TakeRequestRow(*row)


def _take_row(row: Any) -> TakeRow:  # noqa: ANN401 - a SQLAlchemy Row
    return TakeRow(
        take=row[0],
        job_status=row[1],
        job_is_deleted=bool(row[2]),
        hidden_from_library=bool(row[3]),
        output_id=row[4],
        output_expired=bool(row[5]),
    )


def _joined_select() -> Any:  # noqa: ANN401 - a Select over a mixed row
    """``SELECT take, job.status, job.is_deleted, job.hidden, output.id, output expired``."""
    held = exists().where(LibraryAssetHold.output_id == GenerationOutput.id)
    return (
        select(
            StudioShotTake,
            GenerationJob.status,
            func.coalesce(GenerationJob.is_deleted, False),
            func.coalesce(GenerationJob.hidden_from_library, False),
            GenerationOutput.id,
            func.coalesce(and_(GenerationOutput.expires_at <= func.now(), ~held), False),
        )
        .outerjoin(GenerationJob, GenerationJob.id == StudioShotTake.job_id)
        .outerjoin(
            GenerationOutput,
            and_(
                GenerationOutput.job_id == GenerationJob.id,
                GenerationOutput.is_thumbnail.is_(False),
                GenerationOutput.output_index == 0,
            ),
        )
    )


class StudioTakeRepository:
    """Data access for ``studio_shot_takes`` (joined to their job and output where it is read)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_owner_quota(self, user_id: UUID) -> None:
        """Serialize this user's queued-take limit check until the transaction ends.

        Taken after the track and audio locks; nothing takes it before either, so it joins no
        cycle. A hash collision only serializes two unrelated users.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:ns, hashtext(:uid))"),
            {"ns": TAKE_QUOTA_LOCK_NAMESPACE, "uid": str(user_id)},
        )

    @staticmethod
    def _owned(take_id: UUID, user_id: UUID, product_id: str) -> tuple[ColumnElement[bool], ...]:
        return (
            StudioShotTake.id == take_id,
            StudioShotTake.user_id == user_id,
            StudioShotTake.product_id == product_id,
        )

    # -- create ------------------------------------------------------------------------------

    async def insert(
        self,
        *,
        user_id: UUID,
        product_id: str,
        audio_version_id: UUID,
        request_id: UUID,
        shot_id: UUID,
        storyboard_id: UUID,
        fingerprint: str,
        mode: str,
        prompt: str,
        prompt_source: str,
        reference_ids: Sequence[UUID],
        duration_s: int,
        resolution: str,
        aspect_ratio: str,
        quoted_tokens: int,
    ) -> StudioShotTake:
        """Insert a ``queued`` take, due now, for a previously claimed request."""
        result = await self._session.execute(
            pg_insert(StudioShotTake)
            .values(
                id=new_id(),
                user_id=user_id,
                product_id=product_id,
                request_id=request_id,
                audio_version_id=audio_version_id,
                shot_id=shot_id,
                storyboard_id=storyboard_id,
                fingerprint=fingerprint,
                status=StudioTakeStatus.QUEUED.value,
                mode=mode,
                prompt=prompt,
                prompt_source=prompt_source,
                reference_ids=list(reference_ids),
                reference_count=len(reference_ids),
                duration_s=duration_s,
                resolution=resolution,
                aspect_ratio=aspect_ratio,
                quoted_tokens=quoted_tokens,
                # The wall clock, not the transaction's: the takes of one request keep the order
                # they were inserted in, and the submitter sends them oldest first.
                created_at=func.clock_timestamp(),
            )
            .returning(StudioShotTake)
            .execution_options(**_FRESH)
        )
        return result.scalar_one()

    # -- read --------------------------------------------------------------------------------

    async def get(self, take_id: UUID, *, user_id: UUID, product_id: str) -> TakeRow | None:
        result = await self._session.execute(
            _joined_select()
            .where(*self._owned(take_id, user_id, product_id))
            .execution_options(**_FRESH)
        )
        row = result.one_or_none()
        return None if row is None else _take_row(row)

    async def lock(self, take_id: UUID, *, user_id: UUID, product_id: str) -> StudioShotTake | None:
        """``SELECT … FOR UPDATE`` a take, **without** its job (a plain row lock)."""
        result = await self._session.execute(
            select(StudioShotTake)
            .where(*self._owned(take_id, user_id, product_id))
            .with_for_update()
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def list_for_audio(
        self, audio_id: UUID, *, user_id: UUID, product_id: str
    ) -> Sequence[TakeRow]:
        """Every take of an audio version, newest first: **one statement** (takes, jobs, outputs)."""
        result = await self._session.execute(
            _joined_select()
            .where(
                StudioShotTake.audio_version_id == audio_id,
                StudioShotTake.user_id == user_id,
                StudioShotTake.product_id == product_id,
            )
            .order_by(StudioShotTake.created_at.desc(), StudioShotTake.id.desc())
            .execution_options(**_FRESH)
        )
        return [_take_row(row) for row in result.all()]

    async def rows_by_request(
        self, request_id: UUID, *, user_id: UUID, product_id: str
    ) -> Sequence[TakeRow]:
        """The remaining takes of a request, in their insertion (shot) order."""
        result = await self._session.execute(
            _joined_select()
            .where(
                StudioShotTake.request_id == request_id,
                StudioShotTake.user_id == user_id,
                StudioShotTake.product_id == product_id,
            )
            .order_by(StudioShotTake.created_at, StudioShotTake.id)
            .execution_options(**_FRESH)
        )
        return [_take_row(row) for row in result.all()]

    async def rows_by_ids(
        self, take_ids: Collection[UUID], *, user_id: UUID, product_id: str
    ) -> Sequence[TakeRow]:
        if not take_ids:
            return []
        result = await self._session.execute(
            _joined_select()
            .where(
                StudioShotTake.id.in_(take_ids),
                StudioShotTake.user_id == user_id,
                StudioShotTake.product_id == product_id,
            )
            .order_by(StudioShotTake.created_at, StudioShotTake.id)
            .execution_options(**_FRESH)
        )
        return [_take_row(row) for row in result.all()]

    # -- limits and guards -------------------------------------------------------------------

    async def count_in_flight_for_owner(self, *, user_id: UUID, product_id: str) -> int:
        """Takes waiting to be sent plus takes whose job is still working (the 60-take limit)."""
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioShotTake)
            .outerjoin(GenerationJob, GenerationJob.id == StudioShotTake.job_id)
            .where(
                StudioShotTake.user_id == user_id,
                StudioShotTake.product_id == product_id,
                StudioShotTake.status.in_(
                    (StudioTakeStatus.QUEUED.value, StudioTakeStatus.SUBMITTED.value)
                ),
                in_flight_predicate(),
            )
        )
        return result.scalar_one()

    async def counts_per_shot(
        self, audio_id: UUID, shot_ids: Collection[UUID], *, user_id: UUID, product_id: str
    ) -> Mapping[UUID, int]:
        """Rows (not deleted) per shot of the given ones; shots without a take are absent."""
        if not shot_ids:
            return {}
        result = await self._session.execute(
            select(StudioShotTake.shot_id, func.count())
            .where(
                StudioShotTake.audio_version_id == audio_id,
                StudioShotTake.shot_id.in_(shot_ids),
                StudioShotTake.user_id == user_id,
                StudioShotTake.product_id == product_id,
            )
            .group_by(StudioShotTake.shot_id)
        )
        return {row[0]: row[1] for row in result.all()}

    async def has_in_flight_for_audio(self, audio_id: UUID) -> bool:
        result = await self._session.execute(
            select(StudioShotTake.id)
            .outerjoin(GenerationJob, GenerationJob.id == StudioShotTake.job_id)
            .where(StudioShotTake.audio_version_id == audio_id, in_flight_predicate())
            .limit(1)
        )
        return result.first() is not None

    async def has_in_flight_for_track(self, track_id: UUID) -> bool:
        result = await self._session.execute(
            select(StudioShotTake.id)
            .join(StudioTrackAudio, StudioTrackAudio.id == StudioShotTake.audio_version_id)
            .outerjoin(GenerationJob, GenerationJob.id == StudioShotTake.job_id)
            .where(StudioTrackAudio.track_id == track_id, in_flight_predicate())
            .limit(1)
        )
        return result.first() is not None

    # -- write -------------------------------------------------------------------------------

    async def delete(self, take_id: UUID, *, user_id: UUID, product_id: str) -> bool:
        """Delete a take row. A picked take is refused by the foreign key
        (``fk_studio_shot_picks_take``); the service checks first.

        Raises:
            sqlalchemy.exc.IntegrityError: The take is picked; call inside a savepoint.
        """
        result = await self._session.execute(
            delete(StudioShotTake)
            .where(*self._owned(take_id, user_id, product_id))
            .returning(StudioShotTake.id)
        )
        return result.scalar_one_or_none() is not None

    async def set_hidden(
        self, job_id: UUID, *, hidden: bool, user_id: UUID, product_id: str
    ) -> bool:
        """Set the generic ``hidden_from_library`` flag of the owner's job. ``False``: no such job."""
        result = await self._session.execute(
            update(GenerationJob)
            .where(
                GenerationJob.id == job_id,
                GenerationJob.user_id == user_id,
                GenerationJob.product_id == product_id,
            )
            .values(hidden_from_library=hidden)
            .returning(GenerationJob.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    # -- the submitter -----------------------------------------------------------------------

    async def claim_due(
        self, *, limit: int, per_user_cap: int, lease_seconds: int
    ) -> list[ClaimedTake]:
        """Lease up to ``limit`` due ``queued`` takes, oldest first, within each user's cap.

        One short transaction. A **global advisory lock** serializes two claimers, so the cap is
        exact: a user's in-flight count (takes whose job is still working, plus takes another
        claimer holds a live lease on) is read and the leases are written without another claimer
        in between. A user with ``per_user_cap`` in flight gets nothing claimed; another user's
        take still is. The rows are locked ``FOR UPDATE SKIP LOCKED``, the lease is set and
        ``attempts`` bumped (the claim generation).

        Args:
            limit: Most takes claimed in all.
            per_user_cap: Most takes one ``(user, product)`` may have in flight.
            lease_seconds: How long the claim holds the take before it can be claimed again.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:ns, 0)"), {"ns": _TAKE_CLAIM_LOCK_NAMESPACE}
        )
        candidates = (
            (
                await self._session.execute(
                    text(
                        f"""
                        WITH in_flight AS (
                            SELECT t.user_id, t.product_id, count(*) AS n
                            FROM studio_shot_takes t
                            LEFT JOIN generation_jobs j ON j.id = t.job_id
                            WHERE (t.status = 'submitted' AND j.status IN ({_IN_FLIGHT_SQL}))
                               OR (t.status = 'queued' AND t.lease_expires_at > now())
                            GROUP BY t.user_id, t.product_id
                        ), due AS (
                            SELECT t.id, t.user_id, t.product_id, t.created_at,
                                   row_number() OVER (
                                       PARTITION BY t.user_id, t.product_id
                                       ORDER BY t.created_at, t.id
                                   ) AS rn
                            FROM studio_shot_takes t
                            WHERE t.status = 'queued'
                              AND t.next_attempt_at <= now()
                              AND (t.lease_expires_at IS NULL OR t.lease_expires_at <= now())
                        )
                        SELECT d.id
                        FROM due d
                        LEFT JOIN in_flight f
                          ON f.user_id = d.user_id AND f.product_id = d.product_id
                        WHERE d.rn <= :cap - coalesce(f.n, 0)
                        ORDER BY d.created_at, d.id
                        LIMIT :limit
                        """  # noqa: S608 - the interpolated list is a constant of JobStatus
                    ),
                    {"cap": per_user_cap, "limit": limit},
                )
            )
            .scalars()
            .all()
        )
        if not candidates:
            return []
        locked = (
            (
                await self._session.execute(
                    select(StudioShotTake)
                    .where(StudioShotTake.id.in_(candidates))
                    .order_by(StudioShotTake.created_at, StudioShotTake.id)
                    .with_for_update(skip_locked=True)
                    .execution_options(**_FRESH)
                )
            )
            .scalars()
            .all()
        )
        was_leased = {take.id: take.lease_expires_at is not None for take in locked}
        if not locked:
            return []
        result = await self._session.execute(
            update(StudioShotTake)
            .where(
                StudioShotTake.id.in_([take.id for take in locked]),
                StudioShotTake.status == StudioTakeStatus.QUEUED.value,
            )
            .values(
                attempts=StudioShotTake.attempts + 1,
                lease_expires_at=func.now() + timedelta(seconds=lease_seconds),
            )
            .returning(StudioShotTake)
            .execution_options(**_FRESH, synchronize_session=False)
        )
        claimed = sorted(result.scalars().all(), key=lambda take: (take.created_at, take.id))
        return [
            ClaimedTake(
                id=take.id,
                user_id=take.user_id,
                product_id=take.product_id,
                audio_version_id=take.audio_version_id,
                shot_id=take.shot_id,
                attempts=take.attempts,
                was_leased=was_leased[take.id],
                mode=take.mode,
                prompt=take.prompt,
                duration_s=take.duration_s,
                resolution=take.resolution,
                aspect_ratio=take.aspect_ratio,
                reference_ids=tuple(take.reference_ids),
            )
            for take in claimed
        ]

    @staticmethod
    def _claimed(take_id: UUID, attempts: int) -> tuple[ColumnElement[bool], ...]:
        """The guard of every write of one claim: still ``queued``, and still **this** claim."""
        return (
            StudioShotTake.id == take_id,
            StudioShotTake.status == StudioTakeStatus.QUEUED.value,
            StudioShotTake.attempts == attempts,
        )

    async def lock_claimed(self, take_id: UUID, attempts: int) -> StudioShotTake | None:
        """Lock the take iff it is still queued and still claimed by ``attempts``.

        ``None``: another claim owns it now (or it was sent, failed or deleted): write nothing.
        The row lock is held through the upstream call, so a second submitter can never send it.
        """
        result = await self._session.execute(
            select(StudioShotTake)
            .where(*self._claimed(take_id, attempts))
            .with_for_update(skip_locked=True)
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def mark_submitted(
        self, take_id: UUID, attempts: int, *, job_id: UUID
    ) -> StudioShotTake | None:
        """``queued → submitted`` with its job; clears the lease."""
        result = await self._session.execute(
            update(StudioShotTake)
            .where(*self._claimed(take_id, attempts))
            .values(
                status=StudioTakeStatus.SUBMITTED.value,
                job_id=job_id,
                lease_expires_at=None,
                updated_at=func.now(),
            )
            .returning(StudioShotTake)
            .execution_options(**_FRESH, synchronize_session=False)
        )
        return result.scalar_one_or_none()

    async def reschedule(self, take_id: UUID, attempts: int, *, delay_seconds: int) -> bool:
        """A throttled send: stay ``queued``, release the lease, try again after ``delay_seconds``."""
        result = await self._session.execute(
            update(StudioShotTake)
            .where(*self._claimed(take_id, attempts))
            .values(
                lease_expires_at=None,
                next_attempt_at=func.now() + timedelta(seconds=delay_seconds),
                updated_at=func.now(),
            )
            .returning(StudioShotTake.id)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one_or_none() is not None

    async def fail_claimed(
        self, take_id: UUID, attempts: int, *, error_code: str
    ) -> StudioShotTake | None:
        """``queued → failed`` (before a job existed); only this claim may do it."""
        result = await self._session.execute(
            update(StudioShotTake)
            .where(*self._claimed(take_id, attempts))
            .values(
                status=StudioTakeStatus.FAILED.value,
                error_code=error_code,
                lease_expires_at=None,
                updated_at=func.now(),
            )
            .returning(StudioShotTake)
            .execution_options(**_FRESH, synchronize_session=False)
        )
        return result.scalar_one_or_none()

    async def fail_overdue(
        self, *, deadline_seconds: int, error_code: str
    ) -> Sequence[StudioShotTake]:
        """Fail every ``queued`` take, unleased, that has waited longer than the deadline."""
        result = await self._session.execute(
            update(StudioShotTake)
            .where(
                StudioShotTake.status == StudioTakeStatus.QUEUED.value,
                or_(
                    StudioShotTake.lease_expires_at.is_(None),
                    StudioShotTake.lease_expires_at <= func.now(),
                ),
                StudioShotTake.created_at < func.now() - timedelta(seconds=deadline_seconds),
            )
            .values(
                status=StudioTakeStatus.FAILED.value,
                error_code=error_code,
                lease_expires_at=None,
                updated_at=func.now(),
            )
            .returning(StudioShotTake)
            .execution_options(**_FRESH, synchronize_session=False)
        )
        return result.scalars().all()

    async def database_now(self) -> datetime:
        return (await self._session.execute(select(func.now()))).scalar_one()


class StudioShotPickRepository:
    """Data access for ``studio_shot_picks``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_for_audio(
        self, audio_id: UUID, *, user_id: UUID, product_id: str
    ) -> Sequence[StudioShotPick]:
        """Every pick of an audio version: **one statement**."""
        result = await self._session.execute(
            select(StudioShotPick)
            .where(
                StudioShotPick.audio_version_id == audio_id,
                StudioShotPick.user_id == user_id,
                StudioShotPick.product_id == product_id,
            )
            .execution_options(**_FRESH)
        )
        return result.scalars().all()

    async def get(
        self, audio_id: UUID, shot_id: UUID, *, user_id: UUID, product_id: str
    ) -> StudioShotPick | None:
        result = await self._session.execute(
            select(StudioShotPick)
            .where(
                StudioShotPick.audio_version_id == audio_id,
                StudioShotPick.shot_id == shot_id,
                StudioShotPick.user_id == user_id,
                StudioShotPick.product_id == product_id,
            )
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def get_for_take(self, take_id: UUID) -> StudioShotPick | None:
        result = await self._session.execute(
            select(StudioShotPick).where(StudioShotPick.take_id == take_id)
        )
        return result.scalar_one_or_none()

    async def insert(
        self,
        *,
        pick_id: UUID,
        user_id: UUID,
        product_id: str,
        audio_version_id: UUID,
        shot_id: UUID,
        take_id: UUID,
        hold_id: UUID,
    ) -> StudioShotPick:
        """Insert a pick (its id was generated first so the hold could name it).

        Raises:
            sqlalchemy.exc.IntegrityError: The shot already has a pick (``uq_studio_shot_picks_shot``)
                or the take is not this audio's and this shot's; call inside a savepoint.
        """
        result = await self._session.execute(
            pg_insert(StudioShotPick)
            .values(
                id=pick_id,
                user_id=user_id,
                product_id=product_id,
                audio_version_id=audio_version_id,
                shot_id=shot_id,
                take_id=take_id,
                hold_id=hold_id,
            )
            .returning(StudioShotPick)
            .execution_options(**_FRESH)
        )
        return result.scalar_one()

    async def repoint(self, pick_id: UUID, *, take_id: UUID, hold_id: UUID) -> StudioShotPick:
        """Point an existing pick at another take (and the hold that pins its file)."""
        result = await self._session.execute(
            update(StudioShotPick)
            .where(StudioShotPick.id == pick_id)
            .values(take_id=take_id, hold_id=hold_id, updated_at=func.now())
            .returning(StudioShotPick)
            .execution_options(**_FRESH, synchronize_session=False)
        )
        return result.scalar_one()

    async def delete(self, pick_id: UUID) -> None:
        await self._session.execute(delete(StudioShotPick).where(StudioShotPick.id == pick_id))

    async def hold_ids_of_audio(self, audio_id: UUID) -> list[UUID]:
        """Every hold the audio version's picks took (released before an audio delete)."""
        result = await self._session.execute(
            select(StudioShotPick.hold_id)
            .where(StudioShotPick.audio_version_id == audio_id)
            .order_by(StudioShotPick.id)
        )
        return list(result.scalars().all())

    async def hold_ids_of_track(self, track_id: UUID) -> list[UUID]:
        """Every hold the picks of the track's audio versions took (released before a track delete)."""
        result = await self._session.execute(
            select(StudioShotPick.hold_id)
            .join(StudioTrackAudio, StudioTrackAudio.id == StudioShotPick.audio_version_id)
            .where(StudioTrackAudio.track_id == track_id)
            .order_by(StudioShotPick.id)
        )
        return list(result.scalars().all())
