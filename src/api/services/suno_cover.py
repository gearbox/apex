"""Import a Suno song's cover into the caller's library, then let Studio validate it as artwork.

The cover download happens before the quota lock and upload transaction. The route commits the
upload and ledger row first, then sets artwork in a separate transaction so a cover refused by the
release-kit rules remains available in the library for cropping.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.api.services.suno_import import (
    abandon_upload,
    end_read_transaction,
    suno_song_id_of,
)
from src.core.enums import ExternalProvider, StudioUsageKind
from src.core.library_ref import AssetRef, LibraryAssetSource
from src.db.repositories.studio import StudioUsageRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.integrations.suno.errors import SunoCoverUnavailable, SunoImportLimit
from src.studio.errors import AudioVersionNotFound

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.user_content import UploadedImage
    from src.api.services.external_accounts import ExternalAccountService
    from src.api.services.user_content import UserContentService
    from src.core.config import Settings
    from src.integrations.suno.port import SunoClientPort, SunoDownloadFetcherPort

__all__ = ["SunoCover", "SunoCoverImportService"]


def _check_import_quota(recent: int, limit: int) -> None:
    """Raise the typed quota refusal when the shared Suno import budget is exhausted."""
    if recent >= limit:
        raise SunoImportLimit


@dataclass(frozen=True, slots=True)
class SunoCover:
    """The audio version's track and the newly uploaded cover asset."""

    track_id: UUID
    ref: AssetRef


class SunoCoverImportService:
    """Request-scoped cover import. The route owns both write commits (RK-25)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        accounts: ExternalAccountService,
        suno: SunoClientPort,
        fetcher: SunoDownloadFetcherPort,
        uploads: UserContentService,
        settings: Settings,
    ) -> None:
        self._session = session
        self._accounts = accounts
        self._suno = suno
        self._fetcher = fetcher
        self._uploads = uploads
        self._settings = settings
        self._audio = StudioTrackAudioRepository(session)
        self._usage = StudioUsageRepository(session)

    @asynccontextmanager
    async def importing(
        self, audio_id: UUID, user_id: UUID, product_id: str
    ) -> AsyncIterator[SunoCover]:
        """Fetch the cover and store it as a library upload; the caller commits inside the block.

        A failure after the upload, including the caller's commit, rolls back and discards the
        stored object, then re-raises.

        Raises:
            AudioVersionNotFound: The audio version is not owned by the caller.
            AudioNotFromSuno: The audio version does not name a Suno song.
            SunoImportLimit: The user's shared Suno import quota is exhausted.
            SunoCoverUnavailable: Suno has no image for the song.
            ExternalProviderError: The Suno connection or request failed.
            UserContentError: The fetched image could not be stored.
        """
        row = await self._audio.get(audio_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise AudioVersionNotFound
        song_id = suno_song_id_of(row)
        kinds = StudioUsageKind.suno_imports()
        recent = await self._usage.count_last_hour(
            user_id=user_id, product_id=product_id, kinds=kinds
        )
        if recent >= self._settings.suno_imports_per_user_per_hour:
            raise SunoImportLimit

        await end_read_transaction(self._session)
        song = await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.get_song(token, song_id),
        )
        if song.image_url is None:
            raise SunoCoverUnavailable
        data = await self._fetcher.fetch(
            song.image_url, max_bytes=self._settings.max_upload_size_bytes
        )

        uploaded: UploadedImage | None = None
        try:
            await self._usage.lock_import_quota(user_id)
            await self._usage.purge_older_than_hour(
                user_id=user_id, product_id=product_id, kinds=kinds
            )
            recent = await self._usage.count_last_hour(
                user_id=user_id, product_id=product_id, kinds=kinds
            )
            _check_import_quota(recent, self._settings.suno_imports_per_user_per_hour)
            await self._usage.record(
                user_id=user_id,
                product_id=product_id,
                kind=StudioUsageKind.SUNO_COVER_IMPORT,
            )
            uploaded = await self._uploads.upload_image(
                user_id=user_id,
                data=data,
                filename=f"suno-cover-{song_id}",
                content_type="image/jpeg",
            )
            cover = SunoCover(
                track_id=row.track_id,
                ref=AssetRef(source=LibraryAssetSource.UPLOAD, asset_id=uploaded.id),
            )
        except BaseException:
            await abandon_upload(
                self._session,
                self._uploads,
                None if uploaded is None else uploaded.storage_keys or (uploaded.storage_key,),
            )
            raise

        try:
            yield cover
        except BaseException:
            await abandon_upload(
                self._session,
                self._uploads,
                uploaded.storage_keys or (uploaded.storage_key,),
            )
            raise
