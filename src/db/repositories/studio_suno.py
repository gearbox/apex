"""Repository for Suno generations and their song versions (S2b).

Conventions (those of ``studio.py``, P1-9):

* Every request-side query filters ``product_id`` **and** ``user_id`` (the row's own scope), so a
  foreign or cross-product id is simply "not found" - the same 404 as an unknown one. The one
  exception is :meth:`StudioSunoRepository.has_active_for_track`, which guards the cascade of a
  track the caller has already locked. The worker methods work on the rows the worker claimed; its
  claim is cross-tenant by design, like the studio run worker's.
* Writes are Core ``insert/update/delete … RETURNING``; this repository never ``flush()``es or
  ``commit()``s. Locking reads use ``populate_existing``.
* **Every state change of a generation is a guarded** ``UPDATE … WHERE status = <expected> AND
  revision = <claimed> RETURNING`` that bumps ``revision``; a method that returns ``None`` lost
  the race (another actor moved the row, or it is gone), and the caller drops its result.
* A song's "kept" audio version is never stored: :meth:`StudioSunoRepository.kept_audio` derives it
  from ``studio_track_audio`` by the Suno song id. The studio only reads that table here.
* Request side lock order: the per-user generation quota (an advisory lock), then the **track** row.
  A dismiss locks only the generation row. A track delete takes the track row too (after the
  project profile) and never the quota.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import and_, delete, exists, func, literal, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.enums import ExternalProvider, SunoGenerationStatus
from src.core.uid import new_id
from src.db.models.studio import (
    StudioSunoGeneration,
    StudioSunoSong,
    StudioTrack,
    StudioTrackAudio,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.core.enums import SunoSongStatus, SunoVoiceSource

__all__ = ["ClaimedRow", "StudioSunoRepository"]

_GENERATION_QUOTA_LOCK_NAMESPACE: Final = 0x57_05_02
"""Advisory-lock namespace of the per-user Suno generation quota. Its own (the import's is
``0x57_05_01``, the run's ``0x57_0D_10``): a submit takes it **before** the track lock."""

_FRESH: Mapping[str, Any] = {"populate_existing": True}
_GUARDED: Mapping[str, Any] = {"populate_existing": True, "synchronize_session": False}

_ACTIVE: Final = tuple(status.value for status in SunoGenerationStatus.active())


@dataclass(frozen=True, slots=True)
class ClaimedRow:
    """A generation the worker has leased, with the database clock of the claim."""

    row: StudioSunoGeneration
    claimed_at: datetime


@dataclass(frozen=True, slots=True)
class CatalogSongRow:
    """A Suno song plus whether it has become an owned audio version."""

    song: StudioSunoSong
    kept: bool


class StudioSunoRepository:
    """Data access for ``studio_suno_generations`` and ``studio_suno_songs``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _generation_scope(user_id: UUID, product_id: str) -> tuple[ColumnElement[bool], ...]:
        return (
            StudioSunoGeneration.user_id == user_id,
            StudioSunoGeneration.product_id == product_id,
        )

    @staticmethod
    def _song_scope(user_id: UUID, product_id: str) -> tuple[ColumnElement[bool], ...]:
        return (StudioSunoSong.user_id == user_id, StudioSunoSong.product_id == product_id)

    async def list_songs_for_track(
        self,
        track_id: UUID,
        *,
        user_id: UUID,
        product_id: str,
        limit: int = 20,
    ) -> tuple[Sequence[CatalogSongRow], int]:
        """Return newest songs and the total count, deriving ``kept`` through audio ownership."""
        total = (
            select(func.count())
            .select_from(StudioSunoSong)
            .where(
                StudioSunoSong.track_id == track_id,
                *self._song_scope(user_id, product_id),
            )
            .scalar_subquery()
        )
        kept = exists(
            select(StudioTrackAudio.id).where(
                StudioTrackAudio.track_id == track_id,
                StudioTrackAudio.user_id == user_id,
                StudioTrackAudio.product_id == product_id,
                StudioTrackAudio.external_provider == ExternalProvider.SUNO.value,
                StudioTrackAudio.external_ref == StudioSunoSong.external_ref,
            )
        )
        result = await self._session.execute(
            select(StudioSunoSong, kept, total)
            .where(
                StudioSunoSong.track_id == track_id,
                *self._song_scope(user_id, product_id),
            )
            .order_by(StudioSunoSong.created_at.desc(), StudioSunoSong.id.desc())
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        rows = result.all()
        return [CatalogSongRow(song=row[0], kept=bool(row[1])) for row in rows], (
            0 if not rows else int(rows[0][2])
        )

    # -- limits ------------------------------------------------------------------------------

    async def lock_generation_quota(self, user_id: UUID) -> None:
        """Serialize the per-user limit checks of concurrent submits (released at commit).

        Taken **before** the track lock, and nothing takes it after one, so it joins no cycle. A
        hash collision only serializes two unrelated users.
        """
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(:ns, hashtext(:uid))"),
            {"ns": _GENERATION_QUOTA_LOCK_NAMESPACE, "uid": str(user_id)},
        )

    async def count_active(self, *, user_id: UUID, product_id: str) -> int:
        """The user's generations that are ``queued`` or ``submitted``."""
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioSunoGeneration)
            .where(
                *self._generation_scope(user_id, product_id),
                StudioSunoGeneration.status.in_(_ACTIVE),
            )
        )
        return result.scalar_one()

    async def has_active_for_track(self, track_id: UUID) -> bool:
        """Whether the track has a ``queued`` or ``submitted`` generation, which blocks its delete.

        Not owner-scoped, like the run repository's check: what it guards is the cascade, which
        removes every generation of the track. The caller has locked the track as the owner's, and
        holds that lock as ``submit`` does, so no generation can become active after the answer
        (the worker only moves active rows on).
        """
        result = await self._session.execute(
            select(StudioSunoGeneration.id)
            .where(
                StudioSunoGeneration.track_id == track_id,
                StudioSunoGeneration.status.in_(_ACTIVE),
            )
            .limit(1)
        )
        return result.first() is not None

    async def count_track_songs(self, track_id: UUID, *, user_id: UUID, product_id: str) -> int:
        """The track's song versions (dismissed ones are gone)."""
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioSunoSong)
            .where(StudioSunoSong.track_id == track_id, *self._song_scope(user_id, product_id))
        )
        return result.scalar_one()

    async def count_track_queued(self, track_id: UUID, *, user_id: UUID, product_id: str) -> int:
        """The track's generations whose songs do not exist yet (Suno has not accepted them)."""
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioSunoGeneration)
            .where(
                StudioSunoGeneration.track_id == track_id,
                StudioSunoGeneration.status == SunoGenerationStatus.QUEUED.value,
                *self._generation_scope(user_id, product_id),
            )
        )
        return result.scalar_one()

    # -- request side: generations -------------------------------------------------------------

    async def insert_generation(
        self,
        *,
        generation_id: UUID,
        user_id: UUID,
        product_id: str,
        track_id: UUID,
        idempotency_key: str,
        request_hash: str,
        plan_version_id: UUID,
        lyrics_version_id: UUID | None,
        payload: Mapping[str, object],
        voice_source: SunoVoiceSource,
    ) -> StudioSunoGeneration:
        """Insert a ``queued`` generation, due at once.

        Raises:
            sqlalchemy.exc.IntegrityError: The idempotency key was taken
                (``uq_studio_suno_generations_user_idempotency``); call inside
                ``session.begin_nested()``.
        """
        result = await self._session.execute(
            pg_insert(StudioSunoGeneration)
            .values(
                id=generation_id,
                user_id=user_id,
                product_id=product_id,
                track_id=track_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                plan_version_id=plan_version_id,
                lyrics_version_id=lyrics_version_id,
                payload=dict(payload),
                voice_source=voice_source.value,
                status=SunoGenerationStatus.QUEUED.value,
                next_attempt_at=func.now(),
            )
            .returning(StudioSunoGeneration)
            .execution_options(**_FRESH)
        )
        return result.scalar_one()

    async def get_by_key(
        self, *, user_id: UUID, product_id: str, idempotency_key: str
    ) -> StudioSunoGeneration | None:
        result = await self._session.execute(
            select(StudioSunoGeneration)
            .where(
                StudioSunoGeneration.idempotency_key == idempotency_key,
                *self._generation_scope(user_id, product_id),
            )
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def get_generation(
        self, generation_id: UUID, *, user_id: UUID, product_id: str
    ) -> StudioSunoGeneration | None:
        result = await self._session.execute(
            select(StudioSunoGeneration)
            .where(
                StudioSunoGeneration.id == generation_id,
                *self._generation_scope(user_id, product_id),
            )
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def lock_generation(
        self, generation_id: UUID, *, user_id: UUID, product_id: str
    ) -> StudioSunoGeneration | None:
        """``SELECT … FOR UPDATE`` the generation: serializes concurrent dismisses of its songs."""
        result = await self._session.execute(
            select(StudioSunoGeneration)
            .where(
                StudioSunoGeneration.id == generation_id,
                *self._generation_scope(user_id, product_id),
            )
            .with_for_update()
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def list_for_track(
        self,
        track_id: UUID,
        *,
        user_id: UUID,
        product_id: str,
        limit: int,
        cursor_ts: datetime | None = None,
        cursor_id: UUID | None = None,
    ) -> Sequence[StudioSunoGeneration] | None:
        """Newest-first keyset page of a track's generations (``limit + 1`` rows), in **one**
        statement that also proves the track is the caller's.

        Returns:
            ``None`` when the track is not the caller's; else the page (possibly empty).
        """
        on = [
            StudioSunoGeneration.track_id == StudioTrack.id,
            *self._generation_scope(user_id, product_id),
        ]
        if cursor_ts is not None and cursor_id is not None:
            on.append(
                tuple_(StudioSunoGeneration.created_at, StudioSunoGeneration.id)
                < tuple_(literal(cursor_ts), literal(cursor_id))
            )
        result = await self._session.execute(
            select(StudioTrack.id, StudioSunoGeneration)
            .select_from(StudioTrack)
            .outerjoin(StudioSunoGeneration, and_(*on))
            .where(
                StudioTrack.id == track_id,
                StudioTrack.user_id == user_id,
                StudioTrack.product_id == product_id,
            )
            .order_by(StudioSunoGeneration.created_at.desc(), StudioSunoGeneration.id.desc())
            .limit(limit + 1)
            .execution_options(**_FRESH)
        )
        rows = result.all()
        if not rows:
            return None
        return [generation for _, generation in rows if generation is not None]

    async def delete_generation(
        self, generation_id: UUID, *, user_id: UUID, product_id: str
    ) -> bool:
        result = await self._session.execute(
            delete(StudioSunoGeneration)
            .where(
                StudioSunoGeneration.id == generation_id,
                *self._generation_scope(user_id, product_id),
            )
            .returning(StudioSunoGeneration.id)
        )
        return result.scalar_one_or_none() is not None

    # -- request side: songs -------------------------------------------------------------------

    async def songs_of(
        self, generation_ids: Collection[UUID], *, user_id: UUID, product_id: str
    ) -> Sequence[StudioSunoSong]:
        """The songs of ``generation_ids``, by generation then position: **one** statement."""
        if not generation_ids:
            return []
        result = await self._session.execute(
            select(StudioSunoSong)
            .where(
                StudioSunoSong.generation_id.in_(list(generation_ids)),
                *self._song_scope(user_id, product_id),
            )
            .order_by(StudioSunoSong.generation_id, StudioSunoSong.position)
            .execution_options(**_FRESH)
        )
        return result.scalars().all()

    async def kept_audio(
        self,
        track_id: UUID,
        *,
        user_id: UUID,
        product_id: str,
        external_refs: Collection[str],
    ) -> dict[str, UUID]:
        """``{Suno song id: audio version id}`` for the songs of ``external_refs`` that the track
        has an audio version of (its newest one): **one** statement. This join is what "kept"
        means; there is no stored flag."""
        if not external_refs:
            return {}
        result = await self._session.execute(
            select(StudioTrackAudio.external_ref, StudioTrackAudio.id)
            .where(
                StudioTrackAudio.track_id == track_id,
                StudioTrackAudio.user_id == user_id,
                StudioTrackAudio.product_id == product_id,
                StudioTrackAudio.external_provider == ExternalProvider.SUNO.value,
                StudioTrackAudio.external_ref.in_(list(external_refs)),
            )
            .order_by(StudioTrackAudio.version_number)
        )
        # Ascending, so the newest version of a song wins.
        return {ref: audio_id for ref, audio_id in result.all() if ref is not None}

    async def get_song(
        self, song_id: UUID, *, user_id: UUID, product_id: str
    ) -> StudioSunoSong | None:
        result = await self._session.execute(
            select(StudioSunoSong)
            .where(StudioSunoSong.id == song_id, *self._song_scope(user_id, product_id))
            .execution_options(**_FRESH)
        )
        return result.scalar_one_or_none()

    async def get_song_with_generation(
        self, song_id: UUID, *, user_id: UUID, product_id: str
    ) -> tuple[StudioSunoSong, StudioSunoGeneration] | None:
        """The song and its generation, read in one statement (one snapshot)."""
        result = await self._session.execute(
            select(StudioSunoSong, StudioSunoGeneration)
            .join(StudioSunoGeneration, StudioSunoGeneration.id == StudioSunoSong.generation_id)
            .where(StudioSunoSong.id == song_id, *self._song_scope(user_id, product_id))
            .execution_options(**_FRESH)
        )
        row = result.one_or_none()
        return None if row is None else (row[0], row[1])

    async def delete_song(self, song_id: UUID, *, user_id: UUID, product_id: str) -> bool:
        result = await self._session.execute(
            delete(StudioSunoSong)
            .where(StudioSunoSong.id == song_id, *self._song_scope(user_id, product_id))
            .returning(StudioSunoSong.id)
        )
        return result.scalar_one_or_none() is not None

    async def count_generation_songs(
        self, generation_id: UUID, *, user_id: UUID, product_id: str
    ) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioSunoSong)
            .where(
                StudioSunoSong.generation_id == generation_id,
                *self._song_scope(user_id, product_id),
            )
        )
        return result.scalar_one()

    # -- worker side ---------------------------------------------------------------------------

    async def claim_due(
        self,
        status: SunoGenerationStatus,
        *,
        limit: int,
        lease_seconds: float,
        count_attempt: bool,
    ) -> list[ClaimedRow]:
        """Lease up to ``limit`` due generations of ``status``, oldest due first, skipping rows
        another worker holds. ``count_attempt`` counts a submit attempt.

        Each claim bumps ``revision``: the claimed value is what the later writes are guarded by.
        """
        due = await self._session.execute(
            select(StudioSunoGeneration.id, func.now())
            .where(
                StudioSunoGeneration.status == status.value,
                StudioSunoGeneration.next_attempt_at <= func.now(),
                or_(
                    StudioSunoGeneration.lease_expires_at.is_(None),
                    StudioSunoGeneration.lease_expires_at < func.now(),
                ),
            )
            .order_by(StudioSunoGeneration.next_attempt_at, StudioSunoGeneration.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        found = due.all()
        if not found:
            return []
        claimed_at: datetime = found[0][1]
        result = await self._session.execute(
            update(StudioSunoGeneration)
            .where(StudioSunoGeneration.id.in_([row[0] for row in found]))
            .values(
                lease_expires_at=func.now() + timedelta(seconds=lease_seconds),
                attempts=StudioSunoGeneration.attempts + (1 if count_attempt else 0),
                revision=StudioSunoGeneration.revision + 1,
            )
            .returning(StudioSunoGeneration)
            .execution_options(**_GUARDED)
        )
        return [ClaimedRow(row=row, claimed_at=claimed_at) for row in result.scalars().all()]

    async def database_now(self) -> datetime:
        """The database clock (``created_at`` / ``submitted_at`` come from it, so deadlines are
        compared against it, never against the process clock)."""
        return (await self._session.execute(select(func.now()))).scalar_one()

    async def songs_for_worker(self, generation_id: UUID) -> Sequence[StudioSunoSong]:
        result = await self._session.execute(
            select(StudioSunoSong)
            .where(StudioSunoSong.generation_id == generation_id)
            .order_by(StudioSunoSong.position)
            .execution_options(**_FRESH)
        )
        return result.scalars().all()

    def _guard(
        self, generation_id: UUID, status: SunoGenerationStatus, revision: int
    ) -> tuple[ColumnElement[bool], ...]:
        return (
            StudioSunoGeneration.id == generation_id,
            StudioSunoGeneration.status == status.value,
            StudioSunoGeneration.revision == revision,
        )

    async def _transition(
        self,
        generation_id: UUID,
        status: SunoGenerationStatus,
        revision: int,
        values: Mapping[str, object],
    ) -> StudioSunoGeneration | None:
        """One guarded change from ``status`` at ``revision``; every change releases the lease."""
        result = await self._session.execute(
            update(StudioSunoGeneration)
            .where(*self._guard(generation_id, status, revision))
            .values(**values, lease_expires_at=None, revision=StudioSunoGeneration.revision + 1)
            .returning(StudioSunoGeneration)
            .execution_options(**_GUARDED)
        )
        return result.scalar_one_or_none()

    async def mark_submitted(
        self, generation_id: UUID, *, revision: int, next_in_seconds: float
    ) -> StudioSunoGeneration | None:
        """``queued → submitted``: Suno accepted the request; the first poll is due soon."""
        return await self._transition(
            generation_id,
            SunoGenerationStatus.QUEUED,
            revision,
            {
                "status": SunoGenerationStatus.SUBMITTED.value,
                "submitted_at": func.now(),
                "next_attempt_at": func.now() + timedelta(seconds=next_in_seconds),
            },
        )

    async def reschedule(
        self,
        generation_id: UUID,
        *,
        status: SunoGenerationStatus,
        revision: int,
        delay_seconds: float,
    ) -> StudioSunoGeneration | None:
        """Keep the generation in ``status``, due again after ``delay_seconds``."""
        return await self._transition(
            generation_id,
            status,
            revision,
            {"next_attempt_at": func.now() + timedelta(seconds=delay_seconds)},
        )

    async def succeed(self, generation_id: UUID, *, revision: int) -> StudioSunoGeneration | None:
        """``submitted → succeeded``."""
        return await self._transition(
            generation_id,
            SunoGenerationStatus.SUBMITTED,
            revision,
            {"status": SunoGenerationStatus.SUCCEEDED.value, "finished_at": func.now()},
        )

    async def fail(
        self,
        generation_id: UUID,
        *,
        status: SunoGenerationStatus,
        revision: int,
        error_code: str,
        suno_code: str | None = None,
    ) -> StudioSunoGeneration | None:
        """``status → failed``. The songs stay: the user may already own them at Suno."""
        return await self._transition(
            generation_id,
            status,
            revision,
            {
                "status": SunoGenerationStatus.FAILED.value,
                "finished_at": func.now(),
                "error_code": error_code,
                "suno_code": suno_code,
            },
        )

    async def insert_song(
        self,
        *,
        generation: StudioSunoGeneration,
        external_ref: str,
        position: int,
        status: SunoSongStatus,
    ) -> StudioSunoSong:
        """One song of a generation Suno just accepted.

        Raises:
            sqlalchemy.exc.IntegrityError: The owner already has this Suno song
                (``uq_studio_suno_songs_owner_external_ref``).
        """
        result = await self._session.execute(
            pg_insert(StudioSunoSong)
            .values(
                id=new_id(),
                user_id=generation.user_id,
                product_id=generation.product_id,
                generation_id=generation.id,
                track_id=generation.track_id,
                external_ref=external_ref,
                position=position,
                status=status.value,
            )
            .returning(StudioSunoSong)
            .execution_options(**_FRESH)
        )
        return result.scalar_one()

    async def update_song(
        self,
        song_id: UUID,
        *,
        status: SunoSongStatus,
        title: str | None,
        duration_ms: int | None,
        image_url: str | None,
        song_url: str | None,
    ) -> None:
        """Write what Suno says about a song (the caller holds the generation's guarded row)."""
        await self._session.execute(
            update(StudioSunoSong)
            .where(StudioSunoSong.id == song_id)
            .values(
                status=status.value,
                title=title,
                duration_ms=duration_ms,
                image_url=image_url,
                song_url=song_url,
            )
            .execution_options(synchronize_session=False)
        )
