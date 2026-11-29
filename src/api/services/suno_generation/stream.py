"""Listening to a generated song through Apex (SG-5, prompt §7.4): Suno's audio stream, passed
through. Nothing is stored, and the user's Suno token never leaves Apex.

The one database read - the caller owns the song and it can play - is **ended before Suno is
called**: no connection waits behind a listener. A token Suno refuses is refreshed and the call
repeated before the first byte, because the stream opens inside ``call_with_token``; after the
first byte a failure ends the response.

Logs carry Apex ids and codes: never the Suno song id, a URL or a title.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from src.core.enums import ExternalProvider, SunoSongStatus
from src.db.repositories.studio_suno import StudioSunoRepository
from src.integrations.suno.errors import SunoError, SunoSongNotReady
from src.studio.errors import StudioNotFound

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from contextlib import AbstractAsyncContextManager
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.external_accounts import ExternalAccountService
    from src.integrations.suno.port import SunoClientPort, SunoStream

__all__ = ["OpenSunoStream", "SunoSongStreamService"]

logger = structlog.get_logger(__name__)


class OpenSunoStream:
    """An open audio stream the response passes on. Closed by :meth:`chunks` when it ends, and by
    :meth:`aclose` (idempotent) when the body is never read."""

    def __init__(
        self, context: AbstractAsyncContextManager[SunoStream], stream: SunoStream, song_id: UUID
    ) -> None:
        self._context = context
        self._song_id = song_id
        self._closed = False
        self.status_code = stream.status_code
        self.content_type = stream.content_type
        self.content_length = stream.content_length
        self.content_range = stream.content_range
        self.accept_ranges = stream.accept_ranges
        self._body = stream.body

    async def chunks(self) -> AsyncIterator[bytes]:
        """The audio, then the stream is closed. A transfer Suno breaks off ends the response
        abnormally (so a truncated song never looks complete)."""
        try:
            async for chunk in self._body:
                yield chunk
        except SunoError as exc:
            logger.warning(
                "suno_generation.stream_broke_off", song_id=str(self._song_id), error=exc.code
            )
            raise
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._context.__aexit__(None, None, None)


class SunoSongStreamService:
    """Request-scoped."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        accounts: ExternalAccountService,
        suno: SunoClientPort,
    ) -> None:
        self._session = session
        self._repo = StudioSunoRepository(session)
        self._accounts = accounts
        self._suno = suno

    async def open(
        self, song_id: UUID, user_id: UUID, product_id: str, *, range_header: str | None
    ) -> OpenSunoStream:
        """Open the song's audio stream.

        Raises:
            StudioNotFound: No such song for the caller.
            SunoSongNotReady: Suno cannot play it yet (or it failed there).
            ExternalProviderError: Not connected, a connection to renew, or a Suno failure.
        """
        song = await self._repo.get_song(song_id, user_id=user_id, product_id=product_id)
        if song is None:
            raise StudioNotFound
        if SunoSongStatus(song.status) not in SunoSongStatus.streamable():
            raise SunoSongNotReady
        external_ref = song.external_ref
        # The request has no more database work: give the connection back before Suno.
        await self._session.commit()

        async def enter(token: str) -> OpenSunoStream:
            context = self._suno.open_stream(token, external_ref, range_header=range_header)
            # A refused token raises here, so the account service can refresh and call again.
            return OpenSunoStream(context, await context.__aenter__(), song_id)

        return await self._accounts.call_with_token(
            user_id, product_id, ExternalProvider.SUNO, enter
        )
