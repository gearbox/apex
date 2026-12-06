"""Browse and read the user's own Suno library (SL-3): pass-through data, never stored.

List items expose only whether a song has lyrics; the dedicated song read returns its text and
options for the user to import. Titles and text are user content and are never logged here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import structlog

from src.api.schemas.integrations import (
    SunoSongDetailOut,
    SunoSongOptionsOut,
    SunoSongOut,
    SunoSongPageOut,
)
from src.api.schemas.pagination import decode_suno_cursor, encode_suno_cursor
from src.api.services.suno_song_options import plan_options_from_song
from src.core.enums import ExternalProvider
from src.integrations.suno.errors import InvalidSunoCursor, SunoSongNotReady

logger = structlog.get_logger(__name__)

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

    async def get_song(self, user_id: UUID, product_id: str, song_id: str) -> SunoSongDetailOut:
        """Read one song's text and options without downloading or storing anything."""
        song = await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.get_song(token, song_id),
        )
        if song.status != "complete":
            raise SunoSongNotReady
        if song.duration_s is None:
            raise SunoSongNotReady
        prefill = plan_options_from_song(song.options)
        has_lyrics = bool((song.lyrics or "").strip())
        logger.info(
            "suno.song.read",
            song_id=song.id,
            has_lyrics=has_lyrics,
            has_options=prefill is not None,
        )
        return SunoSongDetailOut(
            id=song.id,
            title=song.title,
            duration_ms=round(song.duration_s * 1000),
            created_at=song.created_at,
            image_url=song.image_url,
            has_lyrics=has_lyrics,
            style=song.style or "",
            exclude=song.negative_style or "",
            lyrics=song.lyrics or "",
            options=(
                None
                if prefill is None
                else SunoSongOptionsOut(
                    model=prefill.model,
                    weirdness=prefill.controls.weirdness,
                    style_influence=prefill.controls.style_influence,
                    variety=prefill.controls.variety,
                )
            ),
            max_mode=song.options.max_mode,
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
