"""Owner-scoped SQL for Studio track releases (M3)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import and_, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.uid import new_id
from src.db.models.library import LibraryProject
from src.db.models.studio import (
    StudioArtist,
    StudioProjectProfile,
    StudioTrack,
    StudioTrackAudio,
    StudioTrackRelease,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import date, datetime
    from uuid import UUID

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.core.enums import StudioReleaseDestination
    from src.db.models.studio import StudioTrackRelease as ReleaseModel

__all__ = ["ReleaseCatalogRow", "StudioTrackReleaseRepository"]


@dataclass(frozen=True, slots=True)
class ReleaseCatalogRow:
    """One release joined to its track, project, artist, and optional audio version."""

    release: ReleaseModel
    track_title: str
    project_id: UUID
    project_name: str
    artist_id: UUID | None
    artist_name: str | None
    audio_version_number: int | None


class StudioTrackReleaseRepository:
    """Data access for track releases. Every read includes the release owner scope."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _owned(release_id: UUID, user_id: UUID, product_id: str) -> tuple[ColumnElement[bool], ...]:
        return (
            StudioTrackRelease.id == release_id,
            StudioTrackRelease.user_id == user_id,
            StudioTrackRelease.product_id == product_id,
        )

    async def insert(
        self,
        *,
        user_id: UUID,
        product_id: str,
        track_id: UUID,
        destination: StudioReleaseDestination,
        label: str | None,
        url: str | None,
        released_on: date | None,
        audio_version_id: UUID | None,
        note: str | None,
    ) -> ReleaseModel:
        result = await self._session.execute(
            pg_insert(StudioTrackRelease)
            .values(
                id=new_id(),
                user_id=user_id,
                product_id=product_id,
                track_id=track_id,
                destination=destination.value,
                label=label,
                url=url,
                released_on=released_on,
                audio_version_id=audio_version_id,
                note=note,
            )
            .returning(StudioTrackRelease)
        )
        return result.scalar_one()

    async def get(self, release_id: UUID, *, user_id: UUID, product_id: str) -> ReleaseModel | None:
        result = await self._session.execute(
            select(StudioTrackRelease)
            .join(
                StudioTrack,
                and_(
                    StudioTrack.id == StudioTrackRelease.track_id,
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                ),
            )
            .where(*self._owned(release_id, user_id, product_id))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def lock(
        self, release_id: UUID, *, user_id: UUID, product_id: str
    ) -> ReleaseModel | None:
        result = await self._session.execute(
            select(StudioTrackRelease)
            .join(
                StudioTrack,
                and_(
                    StudioTrack.id == StudioTrackRelease.track_id,
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                ),
            )
            .where(*self._owned(release_id, user_id, product_id))
            .with_for_update(of=StudioTrackRelease)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def update(
        self,
        release_id: UUID,
        *,
        user_id: UUID,
        product_id: str,
        destination: StudioReleaseDestination,
        label: str | None,
        url: str | None,
        released_on: date | None,
        audio_version_id: UUID | None,
        note: str | None,
    ) -> ReleaseModel | None:
        result = await self._session.execute(
            update(StudioTrackRelease)
            .where(*self._owned(release_id, user_id, product_id))
            .values(
                destination=destination.value,
                label=label,
                url=url,
                released_on=released_on,
                audio_version_id=audio_version_id,
                note=note,
                updated_at=func.now(),
            )
            .returning(StudioTrackRelease)
        )
        return result.scalar_one_or_none()

    async def delete(self, release_id: UUID, *, user_id: UUID, product_id: str) -> bool:
        result = await self._session.execute(
            delete(StudioTrackRelease)
            .where(*self._owned(release_id, user_id, product_id))
            .returning(StudioTrackRelease.id)
        )
        return result.scalar_one_or_none() is not None

    async def count_for_track(self, track_id: UUID, *, user_id: UUID, product_id: str) -> int:
        result = await self._session.execute(
            select(func.count())
            .select_from(StudioTrackRelease)
            .join(
                StudioTrack,
                and_(
                    StudioTrack.id == StudioTrackRelease.track_id,
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                ),
            )
            .where(
                StudioTrackRelease.track_id == track_id,
                StudioTrackRelease.user_id == user_id,
                StudioTrackRelease.product_id == product_id,
            )
        )
        return int(result.scalar_one())

    async def count_by_track(
        self,
        track_ids: Collection[UUID],
        *,
        user_id: UUID,
        product_id: str,
    ) -> dict[UUID, int]:
        """Count releases for a page of tracks in one owner-scoped GROUP BY query."""
        if not track_ids:
            return {}
        result = await self._session.execute(
            select(StudioTrackRelease.track_id, func.count())
            .select_from(StudioTrackRelease)
            .join(
                StudioTrack,
                and_(
                    StudioTrack.id == StudioTrackRelease.track_id,
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                ),
            )
            .where(
                StudioTrackRelease.track_id.in_(list(track_ids)),
                StudioTrackRelease.user_id == user_id,
                StudioTrackRelease.product_id == product_id,
            )
            .group_by(StudioTrackRelease.track_id)
        )
        return {track_id: int(count) for track_id, count in result.all()}

    async def exists_for_audio(self, audio_id: UUID, *, user_id: UUID, product_id: str) -> bool:
        result = await self._session.execute(
            select(
                select(StudioTrackRelease.id)
                .join(
                    StudioTrack,
                    and_(
                        StudioTrack.id == StudioTrackRelease.track_id,
                        StudioTrack.user_id == user_id,
                        StudioTrack.product_id == product_id,
                    ),
                )
                .where(
                    StudioTrackRelease.audio_version_id == audio_id,
                    StudioTrackRelease.user_id == user_id,
                    StudioTrackRelease.product_id == product_id,
                )
                .exists()
            )
        )
        return bool(result.scalar_one())

    async def list_for_track(
        self, track_id: UUID, *, user_id: UUID, product_id: str
    ) -> Sequence[tuple[ReleaseModel, StudioTrackAudio | None]]:
        result = await self._session.execute(
            select(StudioTrackRelease, StudioTrackAudio)
            .join(
                StudioTrack,
                and_(
                    StudioTrack.id == StudioTrackRelease.track_id,
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                ),
            )
            .outerjoin(
                StudioTrackAudio,
                and_(
                    StudioTrackAudio.id == StudioTrackRelease.audio_version_id,
                    StudioTrackAudio.track_id == StudioTrackRelease.track_id,
                    StudioTrackAudio.user_id == user_id,
                    StudioTrackAudio.product_id == product_id,
                ),
            )
            .where(
                StudioTrackRelease.track_id == track_id,
                StudioTrackRelease.user_id == user_id,
                StudioTrackRelease.product_id == product_id,
            )
            .order_by(
                StudioTrackRelease.released_on.desc().nulls_last(),
                StudioTrackRelease.created_at.desc(),
                StudioTrackRelease.id.desc(),
            )
            .execution_options(populate_existing=True)
        )
        return [(row[0], row[1]) for row in result.all()]

    async def get_with_audio(
        self, release_id: UUID, *, user_id: UUID, product_id: str
    ) -> tuple[ReleaseModel, StudioTrackAudio | None] | None:
        result = await self._session.execute(
            select(StudioTrackRelease, StudioTrackAudio)
            .join(
                StudioTrack,
                and_(
                    StudioTrack.id == StudioTrackRelease.track_id,
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                ),
            )
            .outerjoin(
                StudioTrackAudio,
                and_(
                    StudioTrackAudio.id == StudioTrackRelease.audio_version_id,
                    StudioTrackAudio.track_id == StudioTrackRelease.track_id,
                    StudioTrackAudio.user_id == user_id,
                    StudioTrackAudio.product_id == product_id,
                ),
            )
            .where(*self._owned(release_id, user_id, product_id))
            .execution_options(populate_existing=True)
        )
        row = result.one_or_none()
        return None if row is None else (row[0], row[1])

    async def list_page_for_owner(
        self,
        *,
        user_id: UUID,
        product_id: str,
        limit: int,
        track_id: UUID | None = None,
        project_id: UUID | None = None,
        artist_id: UUID | None = None,
        destination: StudioReleaseDestination | None = None,
        cursor_released_on: date | None = None,
        cursor_created_at: datetime | None = None,
        cursor_id: UUID | None = None,
    ) -> Sequence[ReleaseCatalogRow]:
        """Read an owner-scoped MCP page in released-date diary order."""
        statement = (
            select(
                StudioTrackRelease,
                StudioTrack.title,
                StudioTrack.library_project_id,
                LibraryProject.name,
                StudioProjectProfile.artist_id,
                StudioArtist.name,
                StudioTrackAudio.version_number,
            )
            .join(
                StudioTrack,
                and_(
                    StudioTrack.id == StudioTrackRelease.track_id,
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                ),
            )
            .join(
                StudioProjectProfile,
                and_(
                    StudioProjectProfile.library_project_id == StudioTrack.library_project_id,
                    StudioProjectProfile.user_id == user_id,
                    StudioProjectProfile.product_id == product_id,
                ),
            )
            .join(
                LibraryProject,
                and_(
                    LibraryProject.id == StudioTrack.library_project_id,
                    LibraryProject.user_id == user_id,
                    LibraryProject.product_id == product_id,
                ),
            )
            .outerjoin(
                StudioArtist,
                and_(
                    StudioArtist.id == StudioProjectProfile.artist_id,
                    StudioArtist.user_id == user_id,
                    StudioArtist.product_id == product_id,
                ),
            )
            .outerjoin(
                StudioTrackAudio,
                and_(
                    StudioTrackAudio.id == StudioTrackRelease.audio_version_id,
                    StudioTrackAudio.track_id == StudioTrackRelease.track_id,
                    StudioTrackAudio.user_id == user_id,
                    StudioTrackAudio.product_id == product_id,
                ),
            )
            .where(
                StudioTrackRelease.user_id == user_id,
                StudioTrackRelease.product_id == product_id,
            )
        )
        if track_id is not None:
            statement = statement.where(StudioTrackRelease.track_id == track_id)
        if project_id is not None:
            statement = statement.where(StudioTrack.library_project_id == project_id)
        if artist_id is not None:
            statement = statement.where(StudioProjectProfile.artist_id == artist_id)
        if destination is not None:
            statement = statement.where(StudioTrackRelease.destination == destination.value)
        if cursor_created_at is not None and cursor_id is not None:
            created_id_is_older = tuple_(StudioTrackRelease.created_at, StudioTrackRelease.id) < (
                cursor_created_at,
                cursor_id,
            )
            if cursor_released_on is None:
                cursor_filter = and_(StudioTrackRelease.released_on.is_(None), created_id_is_older)
            else:
                cursor_filter = or_(
                    StudioTrackRelease.released_on < cursor_released_on,
                    and_(
                        StudioTrackRelease.released_on == cursor_released_on,
                        created_id_is_older,
                    ),
                    StudioTrackRelease.released_on.is_(None),
                )
            statement = statement.where(cursor_filter)
        result = await self._session.execute(
            statement.order_by(
                StudioTrackRelease.released_on.desc().nulls_last(),
                StudioTrackRelease.created_at.desc(),
                StudioTrackRelease.id.desc(),
            )
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        return [ReleaseCatalogRow(*row) for row in result.all()]
