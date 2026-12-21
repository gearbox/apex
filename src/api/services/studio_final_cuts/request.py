"""Studio final cut, request side: quote, queue, list, read, delete.

**This module never encodes.** A request writes one ``queued`` row holding the cut's frozen plan,
reserves its price in the same transaction and returns; the assembler (``assembler.py``) does the
rest, reading only that row.

``quote`` and ``request`` read readiness through one function (:meth:`StudioFinalCutService._cut`),
so they cannot disagree. ``request`` runs it under the storyboard's locks, **track then audio
version** (the takes request's order), then one user's advisory quota lock.

Logs carry ids, counts and codes only.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import msgspec
import structlog
from sqlalchemy.exc import IntegrityError

from src.api.schemas.studio_final_cuts import (
    FinalCutProblemOut,
    FinalCutQuoteOut,
    FinalCutShotProblemOut,
    FinalCutsOut,
)
from src.api.services.studio_final_cuts.views import final_cut_out
from src.api.services.studio_takes.views import take_view
from src.core.enums import StudioFinalCutProblemCode, StudioFinalCutStatus, VideoResolution
from src.core.uid import new_id
from src.db.integrity import violated_constraint
from src.db.models.studio import FINAL_CUT_REQUEST_USER_IDEMPOTENCY
from src.db.repositories.studio_final_cuts import (
    StudioFinalCutRepository,
    StudioFinalCutRequestRepository,
)
from src.db.repositories.studio_storyboard import StudioStoryboardRepository
from src.db.repositories.studio_takes import StudioShotPickRepository, StudioTakeRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.errors import (
    AudioVersionNotFound,
    FinalCutInProgress,
    FinalCutLimit,
    FinalCutNotFound,
    FinalCutNotReady,
    FinalCutQueueFull,
    FinalCutTooLarge,
    IdempotencyConflict,
    IdempotencyKeyRequired,
    StoryboardIncomplete,
    StoryboardNotFound,
)
from src.studio.final_cut import (
    FINAL_CUT_DIMENSIONS,
    FINAL_CUT_ENCODER_VERSION,
    FINAL_CUT_FPS,
    CutShot,
    ShotProblem,
    default_resolution,
    estimated_max_bytes,
    plan_hash,
    plan_to_json,
    readiness,
)
from src.studio.pricing import PriceSurface, check_expected_price
from src.studio.services.track_audio import lock_owned_audio
from src.studio.storyboard import decode_stored_storyboard
from src.studio.takes import iter_shots

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.studio_final_cuts import FinalCutCreate, FinalCutOut
    from src.api.services.billing import BalanceEvent, BillingService
    from src.api.services.library_holds import AssetHoldService
    from src.api.services.studio_final_cuts.events import StudioFinalCutEvents
    from src.core.config import Settings
    from src.db.models.studio import StudioFinalCut
    from src.studio.storyboard import StoryboardDocument

__all__ = ["FinalCutWrite", "StudioFinalCutService"]

logger = structlog.get_logger(__name__)

_MAX_KEY_LENGTH: Final = 128
_IN_FLIGHT: Final = frozenset(status.value for status in StudioFinalCutStatus.in_flight())


@dataclass(frozen=True, slots=True)
class FinalCutWrite:
    """The cut a request created, or returned; publish it after the commit."""

    row: StudioFinalCut
    created: bool
    """``False`` for an idempotent replay or a de-duplication: nothing was written or charged."""
    balance_event: BalanceEvent | None = None

    @property
    def out(self) -> FinalCutOut:
        return final_cut_out(self.row)


@dataclass(frozen=True, slots=True)
class _Board:
    """A storyboard version read for a cut."""

    storyboard_id: UUID
    audio_id: UUID
    document: StoryboardDocument
    duration_ms: int
    complete: bool


@dataclass(frozen=True, slots=True)
class _Picks:
    """What the audio's picks make of one storyboard version."""

    problems: tuple[ShotProblem, ...]
    default_resolution: VideoResolution | None
    """The lowest among this storyboard's picked takes; ``None`` without any."""
    plan: tuple[CutShot, ...]
    """One entry per shot; empty unless every shot has a usable pick and the song is covered."""


def _request_hash(storyboard_id: UUID, data: FinalCutCreate) -> str:
    """Identity of a request: the storyboard plus the body as sent."""
    return hashlib.sha256(
        f"{storyboard_id}\n".encode() + msgspec.json.encode(data, order="sorted")
    ).hexdigest()


class StudioFinalCutService:
    """Quote, queue, list, read and delete final cuts (one request transaction)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        billing: BillingService,
        holds: AssetHoldService,
        settings: Settings,
        events: StudioFinalCutEvents,
    ) -> None:
        self._session = session
        self._billing = billing
        self._holds = holds
        self._settings = settings
        self._events = events
        self._cuts = StudioFinalCutRepository(session)
        self._requests = StudioFinalCutRequestRepository(session)
        self._boards = StudioStoryboardRepository(session)
        self._audio = StudioTrackAudioRepository(session)
        self._takes = StudioTakeRepository(session)
        self._picks = StudioShotPickRepository(session)

    # ----------------------------------------------------------------------------------------
    # reading
    # ----------------------------------------------------------------------------------------

    async def _board(self, storyboard_id: UUID, user_id: UUID, product_id: str) -> _Board:
        found = await self._boards.get(storyboard_id, user_id=user_id, product_id=product_id)
        if found is None:
            raise StoryboardNotFound
        row, duration_ms = found
        return _Board(
            storyboard_id=row.id,
            audio_id=row.audio_version_id,
            document=decode_stored_storyboard(row.schema_version, row.content),
            duration_ms=duration_ms,
            complete=row.is_complete,
        )

    async def _cut(self, board: _Board, user_id: UUID, product_id: str) -> _Picks:
        """Readiness and, when every shot is ready, the plan (two reads, however many shots)."""
        picked = {
            pick.shot_id: pick.take_id
            for pick in await self._picks.list_for_audio(
                board.audio_id, user_id=user_id, product_id=product_id
            )
        }
        shots = [shot for _, shot in iter_shots(board.document)]
        rows = {
            row.take.id: row
            for row in await self._takes.rows_by_ids(
                {picked[shot.id] for shot in shots if shot.id in picked},
                user_id=user_id,
                product_id=product_id,
            )
        }
        problems = readiness(
            board.document, picked, {take_id: take_view(row) for take_id, row in rows.items()}
        )
        default = default_resolution(row.take.resolution for row in rows.values()) if rows else None
        plan: list[CutShot] = []
        if not problems and board.complete:
            for shot in shots:
                row = rows[picked[shot.id]]
                if row.output_id is None:  # pragma: no cover - a usable take has an output
                    raise RuntimeError("a usable take has no output")
                plan.append(
                    CutShot(
                        shot_id=shot.id,
                        take_id=row.take.id,
                        output_id=row.output_id,
                        start_ms=shot.start_ms,
                        end_ms=shot.end_ms,
                    )
                )
        return _Picks(problems=problems, default_resolution=default, plan=tuple(plan))

    async def _audio_asset_id(self, audio_id: UUID, user_id: UUID, product_id: str) -> UUID:
        """The library asset holding the song (the hold row names it)."""
        audio = await self._audio.get(audio_id, user_id=user_id, product_id=product_id)
        if audio is None:
            raise AudioVersionNotFound
        return audio.asset_id

    # ----------------------------------------------------------------------------------------
    # quote
    # ----------------------------------------------------------------------------------------

    async def quote(
        self,
        storyboard_id: UUID,
        *,
        resolution: VideoResolution | None,
        user_id: UUID,
        product_id: str,
    ) -> FinalCutQuoteOut:
        """Whether this storyboard can be cut, how large it may get and what it costs.

        Read-only, no lock: a confirmation, not a reservation. Every problem is listed at once.

        Raises:
            StoryboardNotFound: No such storyboard for the caller.
        """
        board = await self._board(storyboard_id, user_id, product_id)
        picks = await self._cut(board, user_id, product_id)
        chosen = resolution or picks.default_resolution
        width = height = max_bytes = None
        problems: list[FinalCutProblemOut] = []
        if not board.complete:
            problems.append(
                FinalCutProblemOut(code=StudioFinalCutProblemCode.STORYBOARD_INCOMPLETE)
            )
        if picks.problems:
            problems.append(
                FinalCutProblemOut(
                    code=StudioFinalCutProblemCode.SHOTS_NOT_READY,
                    shots=[
                        FinalCutShotProblemOut(shot_id=item.shot_id, reason=item.reason)
                        for item in picks.problems
                    ],
                )
            )
        if chosen is not None:
            width, height = FINAL_CUT_DIMENSIONS[(board.document.aspect_ratio, chosen)]
            max_bytes = estimated_max_bytes(board.duration_ms, chosen)
            if max_bytes > self._settings.studio_final_cut_max_bytes:
                problems.append(FinalCutProblemOut(code=StudioFinalCutProblemCode.TOO_LARGE))

        existing: StudioFinalCut | None = None
        if not problems and width is not None and height is not None:
            existing = await self._cuts.find_reusable(
                board.audio_id,
                plan_hash(
                    audio_upload_id=await self._audio_asset_id(board.audio_id, user_id, product_id),
                    width=width,
                    height=height,
                    plan=picks.plan,
                ),
                user_id=user_id,
                product_id=product_id,
            )
        return FinalCutQuoteOut(
            ready=not problems,
            problems=problems,
            price_tokens=0 if existing else self._settings.studio_final_cut_price_tokens,
            default_resolution=picks.default_resolution,
            resolution=chosen,
            width=width,
            height=height,
            duration_ms=board.duration_ms,
            estimated_max_bytes=max_bytes,
            existing_cut_id=existing.id if existing else None,
        )

    # ----------------------------------------------------------------------------------------
    # request
    # ----------------------------------------------------------------------------------------

    async def request(
        self,
        storyboard_id: UUID,
        data: FinalCutCreate,
        *,
        idempotency_key: str | None,
        user_id: UUID,
        product_id: str,
    ) -> FinalCutWrite:
        """Queue one cut of the storyboard's picked takes, or return the one that already is it.

        One transaction, the caller's: the row and its reservation commit together or not at all.

        Raises:
            IdempotencyKeyRequired: No usable ``Idempotency-Key``.
            IdempotencyConflict: The key belongs to a different request.
            StoryboardNotFound: No such storyboard for the caller.
            AudioVersionNotFound: Its audio version was deleted while this request waited.
            StoryboardIncomplete: The shots do not cover the whole song.
            FinalCutNotReady: Some shot has no usable pick.
            FinalCutTooLarge: The file could exceed the budget at this resolution.
            FinalCutQueueFull: The user would have too many cuts queued or running.
            FinalCutLimit: The audio version has the most cuts it may keep.
            QuoteChanged: The price differs from ``expected_tokens``.
            InsufficientBalanceError: The balance does not cover the price (``402``).
        """
        key = (idempotency_key or "").strip()
        if not key or len(key) > _MAX_KEY_LENGTH:
            raise IdempotencyKeyRequired
        request_hash = _request_hash(storyboard_id, data)
        replay = await self._replay(key, request_hash, user_id, product_id)
        if replay is not None:
            return replay

        board = await self._board(storyboard_id, user_id, product_id)
        # Track, then audio version. The storyboard is read again once they are held: it may have
        # been deleted while this request waited.
        await lock_owned_audio(self._session, board.audio_id, user_id, product_id)
        board = await self._board(storyboard_id, user_id, product_id)

        if not board.complete:
            raise StoryboardIncomplete
        picks = await self._cut(board, user_id, product_id)
        if picks.problems:
            raise FinalCutNotReady(picks.problems)
        resolution = data.resolution or picks.default_resolution
        if resolution is None:  # pragma: no cover - a complete board with picks has a default
            raise RuntimeError("a ready storyboard has no default resolution")
        width, height = FINAL_CUT_DIMENSIONS[(board.document.aspect_ratio, resolution)]
        max_bytes = estimated_max_bytes(board.duration_ms, resolution)
        if max_bytes > self._settings.studio_final_cut_max_bytes:
            raise FinalCutTooLarge(max_bytes, self._settings.studio_final_cut_max_bytes)

        audio_upload_id = await self._audio_asset_id(board.audio_id, user_id, product_id)
        digest = plan_hash(
            audio_upload_id=audio_upload_id, width=width, height=height, plan=picks.plan
        )
        existing = await self._cuts.find_reusable(
            board.audio_id, digest, user_id=user_id, product_id=product_id
        )
        if existing is not None:

            async def record_reuse() -> FinalCutWrite:
                await self._requests.record(
                    user_id=user_id,
                    product_id=product_id,
                    idempotency_key=key,
                    request_hash=request_hash,
                    final_cut_id=existing.id,
                )
                return FinalCutWrite(row=existing, created=False)

            return await self._record_or_replay(
                key, request_hash, user_id, product_id, record_reuse
            )

        await self._cuts.lock_owner_quota(user_id)
        in_flight = await self._cuts.count_in_flight_for_owner(
            user_id=user_id, product_id=product_id
        )
        if in_flight >= self._settings.studio_final_cuts_in_flight_per_user:
            raise FinalCutQueueFull
        # The audio lock above serialises this count for this audio version.
        per_audio = self._settings.studio_final_cuts_per_audio
        kept = await self._cuts.count_for_audio(
            board.audio_id, user_id=user_id, product_id=product_id
        )
        if kept >= per_audio:
            raise FinalCutLimit(per_audio)
        price = self._settings.studio_final_cut_price_tokens
        check_expected_price(data.expected_tokens, price, surface=PriceSurface.FINAL_CUT)

        cut_id = new_id()
        balance_event: BalanceEvent | None = None

        async def create_cut() -> FinalCutWrite:
            nonlocal balance_event
            row = await self._cuts.insert(
                cut_id=cut_id,
                user_id=user_id,
                product_id=product_id,
                audio_version_id=board.audio_id,
                storyboard_id=board.storyboard_id,
                resolution=resolution.value,
                width=width,
                height=height,
                fps=FINAL_CUT_FPS,
                duration_ms=board.duration_ms,
                encoder_version=FINAL_CUT_ENCODER_VERSION,
                audio_upload_id=audio_upload_id,
                plan=plan_to_json(picks.plan),
                plan_hash=digest,
                price_tokens=price,
            )
            await self._requests.record(
                user_id=user_id,
                product_id=product_id,
                idempotency_key=key,
                request_hash=request_hash,
                final_cut_id=cut_id,
            )
            if price > 0:
                account = await self._billing.resolve_account_for_user(
                    user_id, session=self._session
                )
                reserved = await self._billing.check_and_reserve(
                    account.id,
                    price,
                    cut_id,
                    metadata={"studio_final_cut_id": str(cut_id)},
                    session=self._session,
                    product_id=product_id,
                    user_id=user_id,
                    description="Studio music video",
                )
                row = await self._cuts.set_billing_account(cut_id, account.id)
                balance_event = reserved.event
            return FinalCutWrite(row=row, created=True, balance_event=balance_event)

        write = await self._record_or_replay(key, request_hash, user_id, product_id, create_cut)
        if not write.created:
            return write
        logger.info(
            "studio.final_cut.queued",
            final_cut_id=str(write.row.id),
            audio_id=str(board.audio_id),
            shots=len(picks.plan),
            resolution=resolution.value,
            price_tokens=price,
        )
        return write

    async def _record_or_replay(
        self,
        key: str,
        request_hash: str,
        user_id: UUID,
        product_id: str,
        operation: Callable[[], Awaitable[FinalCutWrite]],
    ) -> FinalCutWrite:
        """Run the accepted request in one savepoint; replay a concurrent winner on key conflict.

        ``operation`` records the key after it has a cut id. For a new cut the same savepoint also
        contains the cut insert and reservation; a de-duplicated request only records its key.
        """
        try:
            async with self._session.begin_nested():
                write = await operation()
        except IntegrityError as exc:
            if violated_constraint(exc, frozenset({FINAL_CUT_REQUEST_USER_IDEMPOTENCY})) is None:
                raise
            replay = await self._replay(key, request_hash, user_id, product_id)
            if replay is None:
                raise
            return replay
        return write

    async def _replay(
        self, key: str, request_hash: str, user_id: UUID, product_id: str
    ) -> FinalCutWrite | None:
        existing = await self._requests.find(
            user_id=user_id, product_id=product_id, idempotency_key=key
        )
        if existing is None:
            return None
        existing_hash, cut = existing
        if existing_hash != request_hash:
            raise IdempotencyConflict
        return FinalCutWrite(row=cut, created=False)

    async def publish(self, write: FinalCutWrite) -> None:
        """Publish what ``write`` changed. Call strictly after the transaction committed."""
        if not write.created:
            return
        await self._events.cut_updated(write.row)
        await self._events.balance_changed(write.balance_event)

    # ----------------------------------------------------------------------------------------
    # list, read, delete
    # ----------------------------------------------------------------------------------------

    async def list_for_audio(self, audio_id: UUID, user_id: UUID, product_id: str) -> FinalCutsOut:
        """The audio version's cuts, newest first.

        Raises:
            AudioVersionNotFound: No such audio version for the caller.
        """
        await self._audio_asset_id(audio_id, user_id, product_id)
        rows = await self._cuts.list_for_audio(audio_id, user_id=user_id, product_id=product_id)
        return FinalCutsOut(final_cuts=[final_cut_out(row) for row in rows])

    async def get(self, cut_id: UUID, user_id: UUID, product_id: str) -> FinalCutOut:
        """One cut.

        Raises:
            FinalCutNotFound: No such cut for the caller.
        """
        row = await self._cuts.get(cut_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise FinalCutNotFound
        return final_cut_out(row)

    async def delete(self, cut_id: UUID, user_id: UUID, product_id: str) -> None:
        """Delete a finished or failed cut. Its video stays in the library, no longer held.

        Locks the cut row only (the completion transaction takes the same one).

        Raises:
            FinalCutNotFound: No such cut for the caller.
            FinalCutInProgress: It is queued or running: it is paid work.
        """
        row = await self._cuts.lock(cut_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise FinalCutNotFound
        if row.status in _IN_FLIGHT:
            raise FinalCutInProgress
        hold_id = row.hold_id
        await self._cuts.delete(cut_id, user_id=user_id, product_id=product_id)
        if hold_id is not None:
            # After the row is gone: its hold key is ``NO ACTION``.
            await self._holds.release([hold_id])
        logger.info("studio.final_cut.deleted", final_cut_id=str(cut_id))
