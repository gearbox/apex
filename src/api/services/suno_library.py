"""Browsing the user's own Suno library (SL-3): a pass-through, never stored.

Each item says whether the song has lyrics, so the app can default the import to bringing them in
or to an audio-only import; **the lyrics themselves are never in this response**. Titles are the
user's content: nothing here logs them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.schemas.integrations import SunoSongOut, SunoSongPageOut
from src.api.schemas.pagination import decode_suno_cursor, encode_suno_cursor
from src.core.enums import ExternalProvider
from src.integrations.suno.errors import InvalidSunoCursor

if TYPE_CHECKING:
    from uuid import UUID

    from src.api.services.external_accounts import ExternalAccountService
    from src.integrations.suno.port import SunoClientPort, SunoSong

__all__ = ["SunoLibraryService"]


class SunoLibraryService:
    def __init__(self, *, accounts: ExternalAccountService, suno: SunoClientPort) -> None:
        self._accounts = accounts
        self._suno = suno

    async def list_songs(
        self, user_id: UUID, product_id: str, *, cursor: str | None, limit: int
    ) -> SunoSongPageOut:
        """One page of the user's finished songs, newest first, as Suno orders them.

        Raises:
            InvalidSunoCursor: ``cursor`` is not one this API issued.
            ExternalProviderError: Not connected, or a Suno failure.
        """
        suno_cursor: str | None = None
        if cursor is not None:
            try:
                suno_cursor = decode_suno_cursor(cursor)
            except ValueError as exc:
                raise InvalidSunoCursor from exc
        page = await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.list_songs(token, cursor=suno_cursor, limit=limit),
        )
        return SunoSongPageOut(
            items=[_song_out(song) for song in page.items],
            next_cursor=(
                None if page.next_cursor is None else encode_suno_cursor(page.next_cursor)
            ),
        )


def _song_out(song: SunoSong) -> SunoSongOut:
    return SunoSongOut(
        id=song.id,
        title=song.title,
        duration_ms=None if song.duration_s is None else round(song.duration_s * 1000),
        created_at=song.created_at,
        has_lyrics=bool((song.lyrics or "").strip()),
        image_url=song.image_url,
    )
