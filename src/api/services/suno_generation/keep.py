"""Keeping a song version (SG-6, prompt §7.2): the one Suno import pipeline, with the documents
the song was made from.

Nothing is downloaded here: :class:`~src.api.services.suno_import.SunoSongImportService` does
every step, so the download-URL rules, the credit confirmation loop, the one-transaction write,
the cleanup and the ledger (kind ``suno_import``) are the import's own. Keeping only says which
song, which track and which plan + lyrics versions.

While the worker is still polling a generation, only a song it has seen ``complete`` can be kept.
Once it stopped - the generation finished, timed out or lost the connection - a song it last saw
unfinished may have finished since: the import reads it live from Suno and decides.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import structlog

from src.api.services.suno_generation.payload import SunoPayload
from src.api.services.suno_import import PinnedDocuments, SongImportCommand
from src.core.enums import SunoGenerationStatus, SunoSongStatus
from src.db.repositories.studio_suno import StudioSunoRepository
from src.integrations.suno.errors import SunoSongNotReady
from src.studio.errors import StudioNotFound

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.studio_suno import SunoSongKeepRequest
    from src.api.services.suno_import import SunoSongImport, SunoSongImportService

__all__ = ["SunoSongKeepService"]

logger = structlog.get_logger(__name__)


def _require_keepable(song: SunoSongStatus, generation: SunoGenerationStatus) -> None:
    if song is SunoSongStatus.COMPLETE:
        return
    if song is SunoSongStatus.ERROR or generation in SunoGenerationStatus.active():
        raise SunoSongNotReady


class SunoSongKeepService:
    """Request-scoped: the session is the import's."""

    def __init__(self, session: AsyncSession, *, imports: SunoSongImportService) -> None:
        self._repo = StudioSunoRepository(session)
        self._imports = imports

    @asynccontextmanager
    async def keeping(
        self, song_id: UUID, user_id: UUID, product_id: str, request: SunoSongKeepRequest
    ) -> AsyncIterator[SunoSongImport]:
        """Keep a song; **the caller commits inside the block**, as for the Suno import.

        Raises:
            StudioNotFound: No such song for the caller.
            SunoSongNotReady: It is not complete (or it failed at Suno).
            ExternalProviderError, StudioError, UserContentError: Anything the Suno import
                raises, among them ``suno_download_requires_credit``.
        """
        found = await self._repo.get_song_with_generation(
            song_id, user_id=user_id, product_id=product_id
        )
        if found is None:
            raise StudioNotFound
        song, generation = found
        _require_keepable(SunoSongStatus(song.status), SunoGenerationStatus(generation.status))
        command = SongImportCommand(
            song_id=song.external_ref,
            documents=PinnedDocuments(
                plan_version_id=generation.plan_version_id,
                lyrics_version_id=generation.lyrics_version_id,
                sang_lyrics=SunoPayload.from_json(generation.payload).lyrics is not None,
            ),
            timing=request.timing,
            confirm_download_credit=request.confirm_download_credit,
        )
        track_id = song.track_id
        logger.info(
            "suno_generation.keep",
            song_id=str(song_id),
            generation_id=str(generation.id),
            track_id=str(track_id),
        )
        async with self._imports.importing(track_id, user_id, product_id, command) as result:
            yield result
