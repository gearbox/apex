"""The worker side of Suno generation: submit the queued jobs, poll the submitted ones (SG-1,
SG-10, SG-11; prompt §8). One :meth:`SunoGenerationProcessor.tick` is one pass of both phases;
``SunoGenerationWorker`` (``src/workers/suno_generation.py``) calls it on an interval.

Rules both phases keep
----------------------
* **No network call inside a database transaction.** Each phase claims its rows in one short
  transaction (a lease for up to two four-exchange MCP sessions, including one 401 refresh), then
  every row of the batch is worked on at the same time, each with its own short transactions.
* **Every state change is guarded** by the row's status and the ``revision`` the claim returned;
  zero rows means another actor moved it (or it was deleted), and the result is dropped.
* Events are published only after the commit that made what they announce.

Submit
------
The frozen request body is sent as it was accepted, under the idempotency key
``apex-sg-{generation id}``, so a retry - after a refusal, a timeout or a crash that lost Suno's
answer - never pays for a second generation: Suno answers the same songs. A retry happens only
until ``SUNO_GENERATION_SUBMIT_DEADLINE_SECONDS`` after the request (far below the 24 hours Suno
keeps a key, SG-11) and at most :data:`SUBMIT_MAX_ATTEMPTS` times. A retry that could only come
after the deadline is not waited for: the generation fails at once.

Poll
----
Each unfinished song is read; the generation settles when all of its songs are ``complete`` or
``error``, or fails at ``SUNO_GENERATION_DEADLINE_SECONDS``. Songs are **never** deleted when a
generation fails: Suno made them on the user's credits, and keeping one reads it live.

Logs carry ids, counts, statuses and codes: never the sent text, a title, a URL or a Suno song id.
"""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Final

import structlog
from sqlalchemy.exc import IntegrityError

from src.api.services.external_accounts import NotConnected, ReauthRequired
from src.api.services.job_state_transition import storable_text
from src.api.services.suno_generation.payload import SunoPayload
from src.core.enums import (
    ExternalProvider,
    SunoGenerationErrorCode,
    SunoGenerationStatus,
    SunoSongStatus,
)
from src.core.external_providers import ExternalProviderError
from src.core.suno_scopes import SUNO_SPEND_SCOPE
from src.db.integrity import violated_constraint
from src.db.models.studio import SUNO_SONG_EXTERNAL_REF
from src.db.repositories.studio_suno import StudioSunoRepository
from src.integrations.suno.errors import (
    SunoIdempotencyConflict,
    SunoRateLimited,
    SunoRequestRefused,
    SunoUnavailable,
)
from src.integrations.suno.port import SunoCreateBody, SunoCreateControls
from src.studio.constraints import SUNO_CLIP_TITLE_MAX

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.external_accounts import ExternalAccountService
    from src.core.config import Settings
    from src.db.models.studio import StudioSunoGeneration, StudioSunoSong
    from src.db.repositories.studio_suno import ClaimedRow
    from src.integrations.suno.port import (
        SunoClientPort,
        SunoCreation,
        SunoCreationPort,
        SunoSong,
    )
    from src.studio.services.suno_generation_events import SunoGenerationEvents

__all__ = [
    "IDEMPOTENCY_KEY_PREFIX",
    "SUBMIT_MAX_ATTEMPTS",
    "SunoGenerationProcessor",
]

logger = structlog.get_logger(__name__)

SUBMIT_MAX_ATTEMPTS: Final = 8
IDEMPOTENCY_KEY_PREFIX: Final = "apex-sg-"
"""The one idempotency key of a generation is this plus its id."""

_BACKOFF_BASE_S: Final = 5
_BACKOFF_MAX_S: Final = 60
_LEASE_TIMEOUTS: Final = 8
"""Four MCP exchanges per session, repeated once after a 401 refresh."""
_URL_MAX: Final = 2_048
_DURATION_MAX_MS: Final = 2**31 - 1

# Suno's clip states (from its tool definitions; ``streaming`` and ``complete`` recorded).
_CLIP_STATUSES: Final = {
    "submitted": SunoSongStatus.PENDING,
    "queued": SunoSongStatus.PENDING,
    "streaming": SunoSongStatus.STREAMING,
    "complete": SunoSongStatus.COMPLETE,
    "error": SunoSongStatus.ERROR,
}
_LOGGABLE_STATUS: Final = re.compile(r"\A[A-Za-z0-9_.-]{1,40}\Z")


@dataclass(frozen=True, slots=True)
class _Claim:
    """A leased generation, copied out of the claim's transaction."""

    id: UUID
    user_id: UUID
    product_id: str
    revision: int
    attempts: int
    payload: SunoPayload
    created_at: datetime
    submitted_at: datetime | None
    claimed_at: datetime
    """The database clock when the row was claimed."""

    @classmethod
    def of(cls, claimed: ClaimedRow) -> _Claim:
        row = claimed.row
        return cls(
            id=row.id,
            user_id=row.user_id,
            product_id=row.product_id,
            revision=row.revision,
            attempts=row.attempts,
            payload=SunoPayload.from_json(row.payload),
            created_at=row.created_at,
            submitted_at=row.submitted_at,
            claimed_at=claimed.claimed_at,
        )


@dataclass(frozen=True, slots=True)
class _Song:
    """What a song version says, as the poll compares and writes it."""

    id: UUID
    external_ref: str
    status: SunoSongStatus
    title: str | None
    duration_ms: int | None
    image_url: str | None
    song_url: str | None

    @classmethod
    def of(cls, row: StudioSunoSong) -> _Song:
        return cls(
            id=row.id,
            external_ref=row.external_ref,
            status=SunoSongStatus(row.status),
            title=row.title,
            duration_ms=row.duration_ms,
            image_url=row.image_url,
            song_url=row.song_url,
        )


@dataclass(frozen=True, slots=True)
class _Poll:
    """What one poll of a generation's songs found."""

    updates: dict[UUID, _Song]
    broken: SunoGenerationErrorCode | None
    """The connection no longer works: nothing more can be polled."""
    retry_after: int
    """Seconds Suno asked to wait, ``0`` for none."""


class SunoGenerationProcessor:
    """One tick's work. Safe to share: it keeps no state between rows."""

    def __init__(
        self,
        *,
        sessions: async_sessionmaker[AsyncSession],
        accounts: ExternalAccountService,
        suno: SunoClientPort,
        creator: SunoCreationPort,
        events: SunoGenerationEvents,
        settings: Settings,
    ) -> None:
        self._sessions = sessions
        self._accounts = accounts
        self._suno = suno
        self._creator = creator
        self._events = events
        self._settings = settings

    async def tick(self) -> None:
        """Submit what is due, then poll what is due.

        Raises:
            Exception: A claim failed. A failure while working on one row never escapes: it is
                logged, and the row comes back when its lease runs out.
        """
        await self.submit_due()
        await self.poll_due()

    async def submit_due(self) -> int:
        """Claim and submit the due ``queued`` generations; how many were claimed."""
        claims = await self._claim(SunoGenerationStatus.QUEUED, count_attempt=True)
        await asyncio.gather(
            *(
                self._guarded(self._submit, claim, "suno_generation.submit_crashed")
                for claim in claims
            )
        )
        return len(claims)

    async def poll_due(self) -> int:
        """Claim and poll the due ``submitted`` generations; how many were claimed."""
        claims = await self._claim(SunoGenerationStatus.SUBMITTED, count_attempt=False)
        await asyncio.gather(
            *(self._guarded(self._poll, claim, "suno_generation.poll_crashed") for claim in claims)
        )
        return len(claims)

    async def _claim(self, status: SunoGenerationStatus, *, count_attempt: bool) -> list[_Claim]:
        async with self._sessions() as session, session.begin():
            rows = await StudioSunoRepository(session).claim_due(
                status,
                limit=self._settings.suno_generation_batch_size,
                lease_seconds=self._settings.suno_http_timeout_seconds * _LEASE_TIMEOUTS,
                count_attempt=count_attempt,
            )
            return [_Claim.of(row) for row in rows]

    @staticmethod
    async def _guarded(
        step: Callable[[_Claim], Awaitable[None]], claim: _Claim, event: str
    ) -> None:
        try:
            await step(claim)
        except Exception as exc:  # the row guard: its lease brings it back
            # By type only: a message could quote the sent text.
            logger.error(event, generation_id=str(claim.id), exc_type=type(exc).__name__)  # noqa: TRY400

    # ----------------------------------------------------------------------------------------
    # submit
    # ----------------------------------------------------------------------------------------

    async def _submit(self, claim: _Claim) -> None:
        # Checked before any call: past the deadline no request may be sent (SG-11).
        if claim.claimed_at > self._submit_deadline(claim):
            await self._fail(
                claim, SunoGenerationStatus.QUEUED, SunoGenerationErrorCode.GENERATION_TIMEOUT
            )
            return
        # Reached only through repeated crashes: refusals stop at the cap themselves.
        if claim.attempts > SUBMIT_MAX_ATTEMPTS:
            await self._fail(
                claim, SunoGenerationStatus.QUEUED, SunoGenerationErrorCode.INTERNAL_ERROR
            )
            return
        try:
            creation = await self._create(claim)
        except SunoIdempotencyConflict:
            # The body is frozen, so Suno cannot have seen the key with another one: a bug.
            logger.error("suno_generation.idempotency_conflict", generation_id=str(claim.id))  # noqa: TRY400
            await self._fail(
                claim, SunoGenerationStatus.QUEUED, SunoGenerationErrorCode.INTERNAL_ERROR
            )
        except (SunoUnavailable, SunoRateLimited) as exc:
            await self._retry_or_fail(claim, exc)
        except ExternalProviderError as exc:
            await self._fail(
                claim,
                SunoGenerationStatus.QUEUED,
                _error_code(exc),
                suno_code=exc.suno_code if isinstance(exc, SunoRequestRefused) else None,
            )
        else:
            await self._accept(claim, creation)

    async def _create(self, claim: _Claim) -> SunoCreation:
        """Send the frozen request, after checking the connection still allows spending."""
        await self._accounts.require_scope(
            claim.user_id, claim.product_id, ExternalProvider.SUNO, SUNO_SPEND_SCOPE
        )
        body = _create_body(claim.payload)
        key = f"{IDEMPOTENCY_KEY_PREFIX}{claim.id}"
        return await self._accounts.call_with_token(
            claim.user_id,
            claim.product_id,
            ExternalProvider.SUNO,
            lambda token: self._creator.create_song(token, body, idempotency_key=key),
        )

    def _submit_deadline(self, claim: _Claim) -> datetime:
        return claim.created_at + timedelta(
            seconds=self._settings.suno_generation_submit_deadline_seconds
        )

    async def _retry_or_fail(self, claim: _Claim, error: ExternalProviderError) -> None:
        """Wait with a growing backoff (or Suno's ``Retry-After``) and send the same request
        again, unless the attempts or the submit window are used up."""
        backoff = min(_BACKOFF_BASE_S * 2 ** (claim.attempts - 1), _BACKOFF_MAX_S)
        delay = max(error.retry_after or 0, backoff)
        async with self._sessions() as session, session.begin():
            repo = StudioSunoRepository(session)
            next_attempt = await repo.database_now() + timedelta(seconds=delay)
            retry = claim.attempts < SUBMIT_MAX_ATTEMPTS and next_attempt <= self._submit_deadline(
                claim
            )
            if retry:
                row = await repo.reschedule(
                    claim.id,
                    status=SunoGenerationStatus.QUEUED,
                    revision=claim.revision,
                    delay_seconds=delay,
                )
                if row is not None:
                    logger.info(
                        "suno_generation.submit_retry",
                        generation_id=str(claim.id),
                        attempts=claim.attempts,
                        delay_seconds=delay,
                        error=error.code,
                    )
                return
        await self._fail(claim, SunoGenerationStatus.QUEUED, _error_code(error))

    async def _accept(self, claim: _Claim, creation: SunoCreation) -> None:
        """``queued → submitted`` with a song version for each song Suno made, in one
        transaction."""
        status = (
            SunoSongStatus.STREAMING if creation.status == "streaming" else SunoSongStatus.PENDING
        )
        try:
            async with self._sessions() as session, session.begin():
                repo = StudioSunoRepository(session)
                row = await repo.mark_submitted(
                    claim.id,
                    revision=claim.revision,
                    next_in_seconds=self._settings.suno_generation_poll_interval_seconds,
                )
                if row is None:  # deleted with its track, or claimed again meanwhile
                    logger.info("suno_generation.claim_lost", generation_id=str(claim.id))
                    return
                songs = [
                    await repo.insert_song(
                        generation=row, external_ref=clip_id, position=position, status=status
                    )
                    for position, clip_id in enumerate(creation.clip_ids)
                ]
                announced = [(song.id, song.status) for song in songs]
        except IntegrityError as exc:
            if violated_constraint(exc, frozenset({SUNO_SONG_EXTERNAL_REF})) is None:
                raise
            # Songs of this request already written under another row: a bug, not a state to
            # settle. The row stays queued and is tried again under the same key.
            logger.error("suno_generation.songs_already_written", generation_id=str(claim.id))  # noqa: TRY400
            return
        logger.info(
            "suno_generation.submitted",
            generation_id=str(claim.id),
            songs=len(announced),
            replayed=creation.replayed,
        )
        await self._events.updated(row, announced)

    # ----------------------------------------------------------------------------------------
    # poll
    # ----------------------------------------------------------------------------------------

    async def _poll(self, claim: _Claim) -> None:
        async with self._sessions() as session:
            songs = [
                _Song.of(row)
                for row in await StudioSunoRepository(session).songs_for_worker(claim.id)
            ]
        found = _Poll(updates={}, broken=None, retry_after=0)
        try:
            found = await self._observe(claim, songs, found.updates)
        except Exception as exc:  # the deadline below must still apply
            logger.error(  # noqa: TRY400 - by type only
                "suno_generation.poll_crashed",
                generation_id=str(claim.id),
                exc_type=type(exc).__name__,
            )
        await self._record_poll(claim, songs, found)

    async def _observe(
        self, claim: _Claim, songs: Sequence[_Song], updates: dict[UUID, _Song]
    ) -> _Poll:
        """Read every unsettled song from Suno. ``updates`` receives each change as it is found,
        so that a later failure keeps the earlier answers."""
        for song in songs:
            if song.status in SunoSongStatus.settled():
                continue
            try:
                clip = await self._read_clip(claim, song.external_ref)
            except (NotConnected, ReauthRequired) as exc:
                return _Poll(updates=updates, broken=_error_code(exc), retry_after=0)
            except SunoRateLimited as exc:
                return _Poll(updates=updates, broken=None, retry_after=exc.retry_after or 0)
            except SunoUnavailable:
                break  # try again next tick
            except ExternalProviderError as exc:
                # One song's refusal (a 404 just after creation, say): the deadline decides.
                logger.warning(
                    "suno_generation.poll_failed", generation_id=str(claim.id), error=exc.code
                )
                continue
            observed = _observed(song, clip, claim.id)
            if observed != song:
                updates[song.id] = observed
        return _Poll(updates=updates, broken=None, retry_after=0)

    async def _read_clip(self, claim: _Claim, external_ref: str) -> SunoSong:
        return await self._accounts.call_with_token(
            claim.user_id,
            claim.product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.get_song(token, external_ref),
        )

    async def _record_poll(self, claim: _Claim, songs: Sequence[_Song], found: _Poll) -> None:
        """Settle or reschedule the generation, and write the songs that changed."""
        if claim.submitted_at is None:  # the database requires it of a submitted row
            raise RuntimeError("a submitted generation has no submit time")
        now_songs = [found.updates.get(song.id, song) for song in songs]
        async with self._sessions() as session, session.begin():
            repo = StudioSunoRepository(session)
            settled = all(song.status in SunoSongStatus.settled() for song in now_songs)
            deadline = claim.submitted_at + timedelta(
                seconds=self._settings.suno_generation_deadline_seconds
            )
            error: SunoGenerationErrorCode | None = None
            if settled:
                if not any(song.status is SunoSongStatus.COMPLETE for song in now_songs):
                    error = SunoGenerationErrorCode.GENERATION_FAILED
            elif found.broken is not None:
                error = found.broken
            elif await repo.database_now() > deadline:
                error = SunoGenerationErrorCode.GENERATION_TIMEOUT

            if error is not None:
                row = await repo.fail(
                    claim.id,
                    status=SunoGenerationStatus.SUBMITTED,
                    revision=claim.revision,
                    error_code=error.value,
                )
            elif settled:
                row = await repo.succeed(claim.id, revision=claim.revision)
            else:
                row = await repo.reschedule(
                    claim.id,
                    status=SunoGenerationStatus.SUBMITTED,
                    revision=claim.revision,
                    delay_seconds=max(
                        self._settings.suno_generation_poll_interval_seconds,
                        min(found.retry_after, _BACKOFF_MAX_S),
                    ),
                )
            if row is None:  # another actor moved the row: drop what was found
                return
            for song in found.updates.values():
                await repo.update_song(
                    song.id,
                    status=song.status,
                    title=song.title,
                    duration_ms=song.duration_ms,
                    image_url=song.image_url,
                    song_url=song.song_url,
                )
        if row.status != SunoGenerationStatus.SUBMITTED.value:
            _log_settled(row, now_songs)
        elif not found.updates:
            return  # nothing a client can see changed
        await self._events.updated(row, [(song.id, song.status.value) for song in now_songs])

    # ----------------------------------------------------------------------------------------

    async def _fail(
        self,
        claim: _Claim,
        status: SunoGenerationStatus,
        error: SunoGenerationErrorCode,
        *,
        suno_code: str | None = None,
    ) -> None:
        async with self._sessions() as session, session.begin():
            repo = StudioSunoRepository(session)
            row = await repo.fail(
                claim.id,
                status=status,
                revision=claim.revision,
                error_code=error.value,
                suno_code=suno_code,
            )
            if row is None:
                return
            songs = [(song.id, song.status) for song in await repo.songs_for_worker(claim.id)]
        logger.info(
            "suno_generation.failed",
            generation_id=str(claim.id),
            error_code=error.value,
            attempts=row.attempts,
        )
        await self._events.updated(row, songs)


def _log_settled(row: StudioSunoGeneration, songs: Sequence[_Song]) -> None:
    logger.info(
        "suno_generation.settled",
        generation_id=str(row.id),
        status=row.status,
        error_code=row.error_code,
        songs_complete=sum(song.status is SunoSongStatus.COMPLETE for song in songs),
        songs=len(songs),
    )


def _create_body(payload: SunoPayload) -> SunoCreateBody:
    """The frozen payload as the adapter's request, field for field."""
    return SunoCreateBody(
        instrumental=payload.instrumental,
        title=payload.title,
        style=payload.style,
        negative_style=payload.negative_style,
        lyrics=payload.lyrics,
        model=payload.model,
        vocal_gender=payload.vocal_gender,
        voice_id=payload.voice_id,
        controls=(
            None
            if payload.controls is None
            or not any(
                value is not None
                for value in (
                    payload.controls.style_influence,
                    payload.controls.weirdness,
                    payload.controls.variety,
                )
            )
            else SunoCreateControls(
                style_influence=payload.controls.style_influence,
                weirdness=payload.controls.weirdness,
                variety=payload.controls.variety,
            )
        ),
    )


def _error_code(error: ExternalProviderError) -> SunoGenerationErrorCode:
    """The generation's ``error_code`` for a failure. A code the enum lacks would be a mapping
    bug: it is logged and reported as ``internal_error``, never stored as an unlisted code."""
    try:
        return SunoGenerationErrorCode(error.code)
    except ValueError:
        logger.error("suno_generation.unmapped_error", code=error.code)  # noqa: TRY400
        return SunoGenerationErrorCode.INTERNAL_ERROR


def _observed(song: _Song, clip: SunoSong, generation_id: UUID) -> _Song:
    """``song`` as Suno describes it now. An unknown state keeps the song's (the deadline decides);
    a title or URL Suno stops sending is kept."""
    status = _CLIP_STATUSES.get(clip.status)
    if status is None:
        # Suno's identifier for a state, safe to log; anything else odd is not quoted.
        logger.warning(
            "suno_generation.unknown_status",
            generation_id=str(generation_id),
            status=clip.status if _LOGGABLE_STATUS.match(clip.status) else "<unexpected>",
        )
        status = song.status
    duration_ms = song.duration_ms
    if status is SunoSongStatus.COMPLETE and clip.duration_s is not None:
        duration_ms = _milliseconds(clip.duration_s)
    return replace(
        song,
        status=status,
        # ``storable_text``: Suno's text has passed no request check, and a U+0000 or a lone
        # surrogate would fail the guarded write.
        title=storable_text(clip.title, SUNO_CLIP_TITLE_MAX) or song.title,
        duration_ms=duration_ms,
        image_url=_url(clip.image_url) or song.image_url,
        song_url=_url(clip.song_url) or song.song_url,
    )


def _milliseconds(seconds: float) -> int | None:
    if not math.isfinite(seconds):
        return None
    value = round(seconds * 1000)
    return value if 0 < value <= _DURATION_MAX_MS else None


def _url(url: str | None) -> str | None:
    """A URL as it can be stored: one too long would be broken by cutting it."""
    if url is None or len(url) > _URL_MAX:
        return None
    return storable_text(url, _URL_MAX)
