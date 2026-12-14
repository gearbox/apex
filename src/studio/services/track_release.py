"""Record and read the destinations where a Studio track has been released (M3)."""

from __future__ import annotations

import unicodedata
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, TypeVar

import msgspec
import structlog
from sqlalchemy.exc import IntegrityError

from src.api.schemas.studio import (
    TrackReleaseAudioOut,
    TrackReleaseCreate,
    TrackReleaseList,
    TrackReleaseOut,
    TrackReleasePatch,
)
from src.core.enums import StudioReleaseDestination
from src.db.integrity import violated_constraint
from src.db.repositories.studio import StudioTrackRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository, TrackAudioRow
from src.db.repositories.studio_track_release import StudioTrackReleaseRepository
from src.studio.constraints import MAX_RELEASES_PER_TRACK, collect_text_issues
from src.studio.errors import (
    AudioVersionNotOnTrack,
    DocumentIssue,
    ReleaseAlreadyExists,
    ReleaseInvalid,
    ReleaseLimitReached,
    ReleaseNotFound,
    StudioDocumentInvalid,
    StudioNotFound,
)
from src.studio.release_links import validate_release_fields

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.studio import StudioTrackAudio, StudioTrackRelease

__all__ = ["TrackReleaseService"]

logger = structlog.get_logger(__name__)

_RELEASE_URL_UNIQUE = "uq_studio_track_releases_url"
_RELEASE_AUDIO_FK = "fk_studio_track_releases_audio_version"
_RELEASE_FIELDS = frozenset(
    {"destination", "label", "url", "released_on", "audio_version_id", "note"}
)
_Value = TypeVar("_Value")


class TrackReleaseService:
    """Business logic for a track's release records. Methods leave transaction ownership to routes."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._tracks = StudioTrackRepository(session)
        self._audio = StudioTrackAudioRepository(session)
        self._releases = StudioTrackReleaseRepository(session)

    async def create(
        self,
        track_id: UUID,
        user_id: UUID,
        product_id: str,
        data: TrackReleaseCreate,
    ) -> TrackReleaseOut:
        """Create a release under the track lock, enforcing the count and same-track audio link."""
        label, url, note = self._text_fields(data, data.label, data.url, data.note)
        label, url = validate_release_fields(data.destination, label, url)
        released_on = self._released_on(data.released_on)

        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        count = await self._releases.count_for_track(
            track_id, user_id=user_id, product_id=product_id
        )
        if count >= MAX_RELEASES_PER_TRACK:
            raise ReleaseLimitReached(MAX_RELEASES_PER_TRACK)

        audio = await self._audio_for_track(data.audio_version_id, track_id, user_id, product_id)
        try:
            async with self._session.begin_nested():
                row = await self._releases.insert(
                    user_id=user_id,
                    product_id=product_id,
                    track_id=track_id,
                    destination=data.destination,
                    label=label,
                    url=url,
                    released_on=released_on,
                    audio_version_id=None if audio is None else audio.id,
                    note=note,
                )
        except IntegrityError as exc:
            self._raise_integrity(exc)
            raise
        logger.info(
            "studio.track_release_created",
            release_id=str(row.id),
            track_id=str(track_id),
            user_id=str(user_id),
            destination=row.destination,
        )
        return self._out(row, audio)

    async def list_for_track(
        self, track_id: UUID, user_id: UUID, product_id: str
    ) -> TrackReleaseList:
        if await self._tracks.get(track_id, user_id=user_id, product_id=product_id) is None:
            raise StudioNotFound
        rows = await self._releases.list_for_track(track_id, user_id=user_id, product_id=product_id)
        return TrackReleaseList(items=[self._out(release, audio) for release, audio in rows])

    async def get(self, release_id: UUID, user_id: UUID, product_id: str) -> TrackReleaseOut:
        found = await self._releases.get_with_audio(
            release_id, user_id=user_id, product_id=product_id
        )
        if found is None:
            raise ReleaseNotFound
        return self._out(*found)

    async def patch(
        self, release_id: UUID, user_id: UUID, product_id: str, data: TrackReleasePatch
    ) -> TrackReleaseOut:
        current = await self._releases.get(release_id, user_id=user_id, product_id=product_id)
        if current is None:
            raise ReleaseNotFound

        if not self._has_patch(data):
            return await self.get(release_id, user_id, product_id)

        values = self._merged_patch(data, current)
        destination, label, url, released_on, audio_version_id, note = self._validate_patch_values(
            data, values
        )

        track = await self._tracks.lock(current.track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise ReleaseNotFound
        locked = await self._releases.lock(release_id, user_id=user_id, product_id=product_id)
        if locked is None:
            raise ReleaseNotFound

        # Re-merge under the track lock in case another PATCH completed after the initial read.
        values = self._merged_patch(data, locked)
        destination, label, url, released_on, audio_version_id, note = self._validate_patch_values(
            data, values
        )
        audio = await self._audio_for_track(audio_version_id, track.id, user_id, product_id)
        try:
            async with self._session.begin_nested():
                updated = await self._releases.update(
                    release_id,
                    user_id=user_id,
                    product_id=product_id,
                    destination=destination,
                    label=label,
                    url=url,
                    released_on=released_on,
                    audio_version_id=None if audio is None else audio.id,
                    note=note,
                )
        except IntegrityError as exc:
            self._raise_integrity(exc)
            raise
        if updated is None:
            raise ReleaseNotFound
        logger.info(
            "studio.track_release_updated",
            release_id=str(release_id),
            track_id=str(track.id),
            user_id=str(user_id),
            destination=updated.destination,
        )
        return self._out(updated, audio)

    async def delete(self, release_id: UUID, user_id: UUID, product_id: str) -> None:
        current = await self._releases.get(release_id, user_id=user_id, product_id=product_id)
        if current is None:
            raise ReleaseNotFound
        track = await self._tracks.lock(current.track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise ReleaseNotFound
        locked = await self._releases.lock(release_id, user_id=user_id, product_id=product_id)
        if locked is None:
            raise ReleaseNotFound
        async with self._session.begin_nested():
            deleted = await self._releases.delete(
                release_id, user_id=user_id, product_id=product_id
            )
        if not deleted:
            raise ReleaseNotFound
        logger.info(
            "studio.track_release_deleted",
            release_id=str(release_id),
            track_id=str(track.id),
            user_id=str(user_id),
            destination=locked.destination,
        )

    async def _audio_for_track(
        self,
        audio_version_id: UUID | None,
        track_id: UUID,
        user_id: UUID,
        product_id: str,
    ) -> TrackAudioRow | None:
        if audio_version_id is None:
            return None
        row = await self._audio.get_on_track(
            audio_version_id, track_id, user_id=user_id, product_id=product_id
        )
        if row is None:
            raise AudioVersionNotOnTrack
        return row

    @staticmethod
    def _out(
        row: StudioTrackRelease, audio: TrackAudioRow | StudioTrackAudio | None
    ) -> TrackReleaseOut:
        return TrackReleaseOut(
            id=row.id,
            track_id=row.track_id,
            destination=StudioReleaseDestination(row.destination),
            label=row.label,
            url=row.url,
            released_on=row.released_on,
            audio=(
                None
                if audio is None
                else TrackReleaseAudioOut(
                    id=audio.id,
                    version_number=audio.version_number,
                    label=audio.label,
                )
            ),
            external_id=row.external_id,
            note=row.note,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    @staticmethod
    def _patch_value(value: _Value | msgspec.UnsetType, stored: _Value) -> _Value:
        return stored if isinstance(value, msgspec.UnsetType) else value

    @staticmethod
    def _merged_patch(
        data: TrackReleasePatch, stored: StudioTrackRelease
    ) -> tuple[
        StudioReleaseDestination, str | None, str | None, date | None, UUID | None, str | None
    ]:
        destination = (
            StudioReleaseDestination(stored.destination)
            if isinstance(data.destination, msgspec.UnsetType)
            else data.destination
        )
        return (
            destination,
            TrackReleaseService._patch_value(data.label, stored.label),
            TrackReleaseService._patch_value(data.url, stored.url),
            TrackReleaseService._patch_value(data.released_on, stored.released_on),
            TrackReleaseService._patch_value(data.audio_version_id, stored.audio_version_id),
            TrackReleaseService._patch_value(data.note, stored.note),
        )

    @classmethod
    def _validate_patch_values(
        cls,
        data: TrackReleasePatch,
        values: tuple[
            StudioReleaseDestination,
            str | None,
            str | None,
            date | None,
            UUID | None,
            str | None,
        ],
    ) -> tuple[
        StudioReleaseDestination, str | None, str | None, date | None, UUID | None, str | None
    ]:
        destination, label, url, released_on, audio_version_id, note = values
        label, url, note = cls._text_fields(data, label, url, note)
        label, url = validate_release_fields(destination, label, url)
        return (
            destination,
            label,
            url,
            cls._released_on(released_on),
            audio_version_id,
            note,
        )

    @staticmethod
    def _text_fields(
        data: TrackReleaseCreate | TrackReleasePatch,
        label: str | None,
        url: str | None,
        note: str | None,
    ) -> tuple[str | None, str | None, str | None]:
        normalized_label = None if label is None else unicodedata.normalize("NFC", label)
        normalized_note = TrackReleaseService._note(note)
        issues: list[DocumentIssue] = []
        collect_text_issues(
            msgspec.structs.replace(
                data,
                label=normalized_label,
                url=url,
                note=normalized_note,
            ),
            issues,
        )
        if issues:
            raise StudioDocumentInvalid(tuple(issues))
        return normalized_label, url, normalized_note

    @staticmethod
    def _has_patch(data: TrackReleasePatch) -> bool:
        return any(
            not isinstance(getattr(data, field), msgspec.UnsetType) for field in _RELEASE_FIELDS
        )

    @staticmethod
    def _released_on(value: date | None) -> date | None:
        if value is None:
            return None
        today = datetime.now(UTC).date()
        if value < date(1950, 1, 1) or value > date.fromordinal(today.toordinal() + 366):
            raise ReleaseInvalid("released_on")
        return value

    @staticmethod
    def _note(value: str | None) -> str | None:
        if value is None:
            return None
        normalized = unicodedata.normalize("NFC", value).strip()
        return normalized or None

    @staticmethod
    def _raise_integrity(exc: IntegrityError) -> None:
        constraint = violated_constraint(exc, frozenset({_RELEASE_URL_UNIQUE, _RELEASE_AUDIO_FK}))
        if constraint == _RELEASE_URL_UNIQUE:
            raise ReleaseAlreadyExists from exc
        if constraint == _RELEASE_AUDIO_FK:
            raise AudioVersionNotOnTrack from exc
