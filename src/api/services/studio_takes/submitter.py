"""The worker side of shot takes: send the queued ones through the ordinary generation path (S4b-5).

A render request only queues. One :meth:`StudioTakeSubmitter.tick` is one pass of this worker's work
(``StudioTakeWorker``, ``src/workers/studio_take.py``, calls it on an interval):

1. Takes that waited longer than the queue deadline fail ``submit_timeout`` (they were never sent,
   so nothing is charged).
2. The due ``queued`` takes are **claimed** in one short transaction: oldest first, at most
   ``STUDIO_TAKES_IN_FLIGHT_PER_USER`` in flight per user (a user with that many working gets
   nothing claimed; another user's take still is), each leased and its ``attempts`` bumped. The
   claim generation (``attempts``) guards every later write of that claim.
3. Each claimed take is sent **in its own session and transaction**: the references are
   re-resolved in their stored order, the request is built from the row and handed to
   ``GenerationService.generate`` with ``defer_commit``, the job is hidden from the library, and the
   take is marked ``submitted`` with its ``job_id`` - **one commit**. The job, its reservation, the
   accepted-task receipt and the link therefore stand or fall together. The job's own status is the
   poller's afterwards.

Outcomes of a send
------------------
* **throttled** (the model's rate limit, or the provider's ``RATE_LIMITED``): rolled back, the take
  stays ``queued`` and is tried again after a backoff of ``min(15 * 2^(attempts-1), 300)`` seconds.
  There is no attempt cap; the queue deadline ends it.
* **permanent** (not enough tokens, the model is not allowed, a reference is gone, the request is
  invalid): rolled back, then the take is marked ``failed`` with its code in a small transaction of
  its own. Nothing is charged: the reservation was in the rolled-back transaction.
* **unexpected**: the exception *type* is logged (a message can quote user text); the take is
  tried again after a backoff, and failed ``internal_error`` after ``MAX_ATTEMPTS`` claims. A worker
  that dies mid-send leaves its lease to run out; the take is then claimed again.

A crash after the provider accepted a task but before our commit is not our problem: the accepted-task
receipt (``src/api/services/video_jobs/receipts.py``) is restored by the rollback and the reconciler
cancels or absorbs the orphan, never charging the user. The retry then sends the take cleanly.

**Never ``generate`` twice for one take without a fresh claim:** the take row is locked ``FOR UPDATE``
under the claim's guard for the whole send, and every write of a claim is guarded by its
``attempts``; a worker that lost its claim finds the guard false and writes nothing.

Logs carry ids, counts and codes only - never a prompt.
"""

from __future__ import annotations

import asyncio
import traceback
from typing import TYPE_CHECKING, Final

import structlog

from src.api.schemas.unified_generation import SourceMediaReference, UnifiedGenerationRequest
from src.api.services.billing_errors import (
    InsufficientBalanceError,
    PriceNotFoundError,
)
from src.api.services.generation.provider_failures import (
    ProviderFailureKind,
    ProviderSubmissionFailedError,
)
from src.api.services.generation.rate_limiter import RateLimitExceededError
from src.api.services.generation.service import (
    AgeVerificationRequiredError,
    ModelDisabledError,
    ModelNotAllowedError,
    ProviderUnavailableError,
    UnsupportedGenerationParameterError,
)
from src.api.services.generation.source_media import SourceMediaValidationError
from src.core.enums import (
    AspectRatio,
    GenerationType,
    ModelType,
    StudioTakeErrorCode,
    VideoResolution,
)
from src.core.library_ref import format_asset_ref
from src.core.product_registry import get_product_config_by_slug
from src.db.repositories.studio_cast import StudioCastReferenceRepository
from src.db.repositories.studio_takes import ClaimedTake, StudioTakeRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.generation.service import GenerationService
    from src.api.services.studio_takes.events import StudioTakeEvents
    from src.core.config import Settings
    from src.db.models.studio import StudioShotTake

__all__ = ["MAX_ATTEMPTS", "StudioTakeSubmitter", "throttle_delay_seconds"]

logger = structlog.get_logger(__name__)

MAX_ATTEMPTS: Final = 5
"""Claims after which an unexpected failure ends the take ``internal_error``."""
_BACKOFF_BASE_S: Final = 15
_BACKOFF_MAX_S: Final = 300
_UNEXPECTED_DELAY_S: Final = 30
_CONCURRENCY: Final = 4
"""Takes sent at the same time: each holds a connection for the length of its upstream call."""


class _Throttled(Exception):
    """The send was throttled; try again later."""


class _Permanent(Exception):
    """The send was refused for good; ``code`` is why."""

    def __init__(self, code: StudioTakeErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


def throttle_delay_seconds(attempts: int) -> int:
    """``min(15 * 2^(attempts - 1), 300)`` seconds before the next try of a throttled take."""
    return min(_BACKOFF_BASE_S * (1 << max(attempts - 1, 0)), _BACKOFF_MAX_S)


# What a refusal of the generation path means for a take. Anything not listed is unexpected.
_PERMANENT: Final[tuple[tuple[type[Exception], StudioTakeErrorCode], ...]] = (
    (InsufficientBalanceError, StudioTakeErrorCode.INSUFFICIENT_TOKENS),
    (ModelNotAllowedError, StudioTakeErrorCode.MODEL_NOT_ALLOWED),
    (ModelDisabledError, StudioTakeErrorCode.MODEL_NOT_ALLOWED),
    (ProviderUnavailableError, StudioTakeErrorCode.MODEL_NOT_ALLOWED),
    (AgeVerificationRequiredError, StudioTakeErrorCode.MODEL_NOT_ALLOWED),
    (PriceNotFoundError, StudioTakeErrorCode.MODEL_NOT_ALLOWED),
    # A reference that was deleted is found by ``_references`` (``reference_missing``); what the
    # generation path refuses about an image (its format, its size, its owner) is an invalid request.
    (SourceMediaValidationError, StudioTakeErrorCode.INVALID_REQUEST),
    (UnsupportedGenerationParameterError, StudioTakeErrorCode.INVALID_REQUEST),
    (ValueError, StudioTakeErrorCode.INVALID_REQUEST),
)
_PERMANENT_KINDS: Final = frozenset(
    {ProviderFailureKind.MODERATION_REJECTED, ProviderFailureKind.INVALID_REQUEST}
)


def _classify(exc: Exception) -> Exception | None:
    """``_Throttled`` / ``_Permanent`` for a refusal that is understood, else ``None``."""
    if isinstance(exc, RateLimitExceededError):
        return _Throttled()
    if isinstance(exc, ProviderSubmissionFailedError):
        if exc.failure.kind is ProviderFailureKind.RATE_LIMITED:
            return _Throttled()
        if exc.failure.kind in _PERMANENT_KINDS:
            return _Permanent(StudioTakeErrorCode.INVALID_REQUEST)
        return None
    for error_type, code in _PERMANENT:
        if isinstance(exc, error_type):
            return _Permanent(code)
    return None


class StudioTakeSubmitter:
    """One tick's work. Safe to share: it keeps no state between takes."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        generation: GenerationService,
        events: StudioTakeEvents,
        settings: Settings,
    ) -> None:
        self._sessions = sessions
        self._generation = generation
        self._events = events
        self._settings = settings

    async def tick(self) -> int:
        """Time out what waited too long, then claim and send what is due.

        Returns:
            How many takes were claimed.

        Raises:
            Exception: A claim failed. A failure while sending one take never escapes: it is
                logged by type and the take comes back by its backoff or its lease.
        """
        await self._time_out_overdue()
        claims = await self._claim()
        gate = asyncio.Semaphore(_CONCURRENCY)

        async def guarded(claim: ClaimedTake) -> None:
            async with gate:
                await self._send(claim)

        await asyncio.gather(*(guarded(claim) for claim in claims))
        return len(claims)

    # ----------------------------------------------------------------------------------------
    # claim and deadline
    # ----------------------------------------------------------------------------------------

    async def _time_out_overdue(self) -> None:
        async with self._sessions() as session, session.begin():
            failed = await StudioTakeRepository(session).fail_overdue(
                deadline_seconds=self._settings.studio_take_queue_deadline_seconds,
                error_code=StudioTakeErrorCode.SUBMIT_TIMEOUT.value,
            )
        for take in failed:
            logger.warning("studio.take.failed", take_id=str(take.id), error_code=take.error_code)
            await self._events.take_updated(take)

    async def _claim(self) -> list[ClaimedTake]:
        async with self._sessions() as session, session.begin():
            return await StudioTakeRepository(session).claim_due(
                limit=self._settings.studio_take_submit_batch,
                per_user_cap=self._settings.studio_takes_in_flight_per_user,
                lease_seconds=self._settings.studio_take_lease_seconds,
            )

    # ----------------------------------------------------------------------------------------
    # one take
    # ----------------------------------------------------------------------------------------

    async def _send(self, claim: ClaimedTake) -> None:
        """Send one claimed take. Never raises (the take's row says what happened)."""
        try:
            # A claimer that died holding it, five times over: stop retrying (unexpected).
            if claim.was_leased and claim.attempts > MAX_ATTEMPTS:
                await self._fail(claim, StudioTakeErrorCode.INTERNAL_ERROR)
                return
            try:
                await self._submit(claim)
            except (_Throttled, _Permanent):
                raise
            except Exception as exc:  # the send guard: what it means is decided below
                outcome = _classify(exc)
                if outcome is None:
                    raise
                raise outcome from None
        except _Throttled:
            await self._throttle(claim)
        except _Permanent as refused:
            await self._fail(claim, refused.code)
        except Exception as exc:  # unexpected: type and frames only, never the message
            logger.error(  # noqa: TRY400 - a message can quote user text
                "studio.take.submit_crashed",
                take_id=str(claim.id),
                attempts=claim.attempts,
                exc_type=type(exc).__name__,
                frames="".join(traceback.format_tb(exc.__traceback__)),
            )
            if claim.attempts >= MAX_ATTEMPTS:
                await self._fail(claim, StudioTakeErrorCode.INTERNAL_ERROR)
            else:
                await self._retry_later(claim, _UNEXPECTED_DELAY_S)

    async def _references(
        self, session: AsyncSession, claim: ClaimedTake
    ) -> list[SourceMediaReference]:
        """The references the take was queued with, in that order, as they are **now**.

        Raises:
            _Permanent: One of them was deleted since: ``reference_missing``. The prompt names its
                images by number, so a take is never sent with fewer or different ones.
        """
        if not claim.reference_ids:
            return []
        found = await StudioCastReferenceRepository(session).list_by_ids(
            claim.reference_ids, user_id=claim.user_id, product_id=claim.product_id
        )
        if any(reference_id not in found for reference_id in claim.reference_ids):
            raise _Permanent(StudioTakeErrorCode.REFERENCE_MISSING)
        return [
            SourceMediaReference(asset_ref=format_asset_ref(found[ref].source, found[ref].asset_id))
            for ref in claim.reference_ids
        ]

    async def _submit(self, claim: ClaimedTake) -> None:
        """One transaction: lock the claim, send it, hide the job, link it. Then publish."""
        callbacks: list[Callable[[], Awaitable[None]]] = []
        async with self._sessions() as session:
            repo = StudioTakeRepository(session)
            try:
                if await repo.lock_claimed(claim.id, claim.attempts) is None:
                    # Another claim owns it now, or it was sent, failed or deleted: no write.
                    logger.info("studio.take.claim_lost", take_id=str(claim.id))
                    await session.rollback()
                    return
                sources = await self._references(session, claim)
                request = UnifiedGenerationRequest(
                    prompt=claim.prompt,
                    generation_type=GenerationType(claim.mode),
                    model=ModelType.WAN_3_VIDEO,
                    source_media=sources or None,
                    aspect_ratio=AspectRatio(claim.aspect_ratio),
                    duration=claim.duration_s,
                    resolution=VideoResolution(claim.resolution),
                )
                created = await self._generation.generate(
                    request,
                    user_id=claim.user_id,
                    session=session,
                    product_config=get_product_config_by_slug(claim.product_id),
                    defer_commit=True,
                    post_commit_callbacks=callbacks,
                )
                # A generic flag: the library lists no output of this job (S4b-4).
                await repo.set_hidden(
                    created.job_id, hidden=True, user_id=claim.user_id, product_id=claim.product_id
                )
                submitted = await repo.mark_submitted(
                    claim.id, claim.attempts, job_id=created.job_id
                )
                if submitted is None:  # pragma: no cover - this transaction holds the row lock
                    raise RuntimeError("a locked claim could not be marked submitted")  # noqa: TRY301
                await session.commit()
            except BaseException:
                # The job, its reservation and the take's link are one unit: none of it stays.
                await session.rollback()
                raise
        logger.info(
            "studio.take.submitted",
            take_id=str(claim.id),
            job_id=str(created.job_id),
            mode=claim.mode,
            duration_s=claim.duration_s,
            attempts=claim.attempts,
        )
        for callback in callbacks:
            await callback()
        await self._events.take_updated(submitted)

    # ----------------------------------------------------------------------------------------
    # what a send can end as
    # ----------------------------------------------------------------------------------------

    async def _throttle(self, claim: ClaimedTake) -> None:
        delay = throttle_delay_seconds(claim.attempts)
        await self._retry_later(claim, delay, event="studio.take.throttled")

    async def _retry_later(
        self, claim: ClaimedTake, delay: int, *, event: str = "studio.take.retry_scheduled"
    ) -> None:
        async with self._sessions() as session, session.begin():
            kept = await StudioTakeRepository(session).reschedule(
                claim.id, claim.attempts, delay_seconds=delay
            )
        if kept:
            logger.info(event, take_id=str(claim.id), attempts=claim.attempts, delay_seconds=delay)

    async def _fail(self, claim: ClaimedTake, code: StudioTakeErrorCode) -> None:
        async with self._sessions() as session, session.begin():
            failed: StudioShotTake | None = await StudioTakeRepository(session).fail_claimed(
                claim.id, claim.attempts, error_code=code.value
            )
        if failed is None:
            return  # another claim moved it first
        logger.warning("studio.take.failed", take_id=str(claim.id), error_code=code.value)
        await self._events.take_updated(failed)
