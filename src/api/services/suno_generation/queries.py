"""Reading generations and their song versions (S2b, prompt §7).

A page of a track's generations is **three statements** whatever its size: the generations (which
also proves the track is the caller's), their songs, and the audio versions those songs were kept
as. "Kept" is derived from ``studio_track_audio`` by the Suno song id; nothing stores it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.schemas.pagination import CursorPage, decode_cursor, encode_cursor
from src.api.schemas.studio_suno import (
    SunoControlsOut,
    SunoGenerationDetailOut,
    SunoGenerationOut,
    SunoSongVersionOut,
)
from src.api.services.suno_generation.payload import SunoPayload
from src.core.enums import (
    SunoGenerationErrorCode,
    SunoGenerationStatus,
    SunoSongStatus,
    SunoVoiceSource,
)
from src.db.repositories.studio_suno import StudioSunoRepository
from src.studio.errors import InvalidCursor, StudioNotFound

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.studio import StudioSunoGeneration, StudioSunoSong

__all__ = ["SunoGenerationQueries", "stream_url_of"]


def stream_url_of(song_id: UUID, status: SunoSongStatus) -> str | None:
    """The same-origin listening path of a song that Suno can play."""
    if status not in SunoSongStatus.streamable():
        return None
    return f"/v1/content/suno-songs/{song_id}"


def _song_out(song: StudioSunoSong, kept_audio_id: UUID | None) -> SunoSongVersionOut:
    status = SunoSongStatus(song.status)
    return SunoSongVersionOut(
        id=song.id,
        generation_id=song.generation_id,
        position=song.position,
        status=status,
        title=song.title,
        duration_ms=song.duration_ms,
        image_url=song.image_url,
        song_url=song.song_url,
        stream_url=stream_url_of(song.id, status),
        kept_audio_id=kept_audio_id,
    )


def _generation_out(
    row: StudioSunoGeneration,
    songs: Sequence[StudioSunoSong],
    kept: Mapping[str, UUID],
) -> SunoGenerationOut:
    payload = SunoPayload.from_json(row.payload)
    return SunoGenerationOut(
        id=row.id,
        track_id=row.track_id,
        status=SunoGenerationStatus(row.status),
        error_code=None if row.error_code is None else SunoGenerationErrorCode(row.error_code),
        detail=None if row.suno_code is None else SunoGenerationDetailOut(suno_code=row.suno_code),
        plan_version_id=row.plan_version_id,
        lyrics_version_id=row.lyrics_version_id,
        model=payload.model,
        vocal_gender=payload.vocal_gender,
        voice_id=payload.voice_id,
        voice_source=SunoVoiceSource(row.voice_source),
        controls=(
            None
            if payload.controls is None
            else SunoControlsOut(
                weirdness=payload.controls.weirdness,
                style_influence=payload.controls.style_influence,
                variety=payload.controls.variety,
            )
        ),
        created_at=row.created_at,
        submitted_at=row.submitted_at,
        finished_at=row.finished_at,
        songs=[_song_out(song, kept.get(song.external_ref)) for song in songs],
    )


class SunoGenerationQueries:
    """Request-scoped reads, scoped to the caller."""

    def __init__(self, session: AsyncSession) -> None:
        self._repo = StudioSunoRepository(session)

    async def list_for_track(
        self,
        track_id: UUID,
        user_id: UUID,
        product_id: str,
        *,
        limit: int,
        cursor: str | None,
    ) -> CursorPage[SunoGenerationOut]:
        """A track's generations, newest first, each with its songs.

        Raises:
            InvalidCursor: ``cursor`` is not one this endpoint issued.
            StudioNotFound: The track is not the caller's.
        """
        try:
            cursor_ts, cursor_id = decode_cursor(cursor) if cursor is not None else (None, None)
        except ValueError as exc:
            raise InvalidCursor from exc
        rows = await self._repo.list_for_track(
            track_id,
            user_id=user_id,
            product_id=product_id,
            limit=limit,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
        )
        if rows is None:
            raise StudioNotFound
        has_more = len(rows) > limit
        page = list(rows[:limit])
        return CursorPage(
            items=await self._describe(track_id, page, user_id, product_id),
            limit=limit,
            has_more=has_more,
            next_cursor=(
                encode_cursor(page[-1].created_at, page[-1].id) if has_more and page else None
            ),
        )

    async def get(self, generation_id: UUID, user_id: UUID, product_id: str) -> SunoGenerationOut:
        """One generation with its songs.

        Raises:
            StudioNotFound: No such generation for the caller.
        """
        row = await self._repo.get_generation(generation_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise StudioNotFound
        return await self.describe(row, user_id, product_id)

    async def describe(
        self, row: StudioSunoGeneration, user_id: UUID, product_id: str
    ) -> SunoGenerationOut:
        """The wire shape of a generation the caller owns."""
        return (await self._describe(row.track_id, [row], user_id, product_id))[0]

    async def _describe(
        self,
        track_id: UUID,
        rows: Sequence[StudioSunoGeneration],
        user_id: UUID,
        product_id: str,
    ) -> list[SunoGenerationOut]:
        """``rows`` (generations of one track) with their songs and kept audio: two statements."""
        songs = await self._repo.songs_of(
            [row.id for row in rows], user_id=user_id, product_id=product_id
        )
        kept = await self._repo.kept_audio(
            track_id,
            user_id=user_id,
            product_id=product_id,
            external_refs=[song.external_ref for song in songs],
        )
        by_generation: dict[UUID, list[StudioSunoSong]] = {}
        for song in songs:
            by_generation.setdefault(song.generation_id, []).append(song)
        return [_generation_out(row, by_generation.get(row.id, []), kept) for row in rows]
