"""Repository for immutable storyboard versions and the audio's current pointer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, insert, literal_column, select, update

from src.db.models.studio import StudioStoryboard, StudioTrackAudio

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class StoryboardSummary:
    id: UUID
    audio_version_id: UUID
    timeline_id: UUID
    version_number: int
    parent_id: UUID | None
    origin: str
    is_complete: bool
    shot_count: int
    duration_ms: int
    created_at: datetime


class StudioStoryboardRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(
        self, storyboard_id: UUID, *, user_id: UUID, product_id: str
    ) -> tuple[StudioStoryboard, int] | None:
        result = await self._session.execute(
            select(StudioStoryboard, StudioTrackAudio.duration_ms)
            .join(StudioTrackAudio, StudioTrackAudio.id == StudioStoryboard.audio_version_id)
            .where(
                StudioStoryboard.id == storyboard_id,
                StudioStoryboard.user_id == user_id,
                StudioStoryboard.product_id == product_id,
            )
        )
        row = result.one_or_none()
        return None if row is None else (row[0], row[1])

    async def list_page(
        self, audio_id: UUID, *, user_id: UUID, product_id: str, limit: int, before: int | None
    ) -> list[StoryboardSummary]:
        query = (
            select(
                StudioStoryboard.id,
                StudioStoryboard.audio_version_id,
                StudioStoryboard.timeline_id,
                StudioStoryboard.version_number,
                StudioStoryboard.parent_id,
                StudioStoryboard.origin,
                StudioStoryboard.is_complete,
                func.jsonb_array_length(
                    func.jsonb_path_query_array(
                        StudioStoryboard.content, literal_column("'$.scenes[*].shots[*]'")
                    )
                ).label("shot_count"),
                StudioTrackAudio.duration_ms,
                StudioStoryboard.created_at,
            )
            .join(StudioTrackAudio, StudioTrackAudio.id == StudioStoryboard.audio_version_id)
            .where(
                StudioStoryboard.audio_version_id == audio_id,
                StudioStoryboard.user_id == user_id,
                StudioStoryboard.product_id == product_id,
            )
            .order_by(StudioStoryboard.version_number.desc())
            .limit(limit + 1)
        )
        if before is not None:
            query = query.where(StudioStoryboard.version_number < before)
        result = await self._session.execute(query)
        return [StoryboardSummary(**row) for row in result.mappings()]

    async def find_sibling(
        self, audio_id: UUID, parent_id: UUID | None, digest: str
    ) -> UUID | None:
        # The caller has locked and scoped the audio. The composite FK also scopes these rows.
        return await self._session.scalar(
            select(StudioStoryboard.id).where(
                StudioStoryboard.audio_version_id == audio_id,
                StudioStoryboard.parent_id.is_not_distinct_from(parent_id),
                StudioStoryboard.content_hash == digest,
            )
        )

    async def count_for_audio(self, audio_id: UUID) -> int:
        result = await self._session.execute(
            select(func.count()).where(StudioStoryboard.audio_version_id == audio_id)
        )
        return result.scalar_one()

    async def count_for_timeline(self, timeline_id: UUID) -> int:
        result = await self._session.execute(
            select(func.count()).where(StudioStoryboard.timeline_id == timeline_id)
        )
        return result.scalar_one()

    async def has_children(self, audio_id: UUID, storyboard_id: UUID) -> bool:
        return (
            await self._session.scalar(
                select(StudioStoryboard.id)
                .where(
                    StudioStoryboard.audio_version_id == audio_id,
                    StudioStoryboard.parent_id == storyboard_id,
                )
                .limit(1)
            )
            is not None
        )

    async def allocate_number(self, audio_id: UUID) -> int:
        result = await self._session.execute(
            update(StudioTrackAudio)
            .where(StudioTrackAudio.id == audio_id)
            .values(next_storyboard_number=StudioTrackAudio.next_storyboard_number + 1)
            .returning(StudioTrackAudio.next_storyboard_number - 1)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one()

    async def insert(
        self,
        *,
        audio: StudioTrackAudio,
        timeline_id: UUID,
        parent_id: UUID | None,
        origin: str,
        version_number: int,
        schema_version: int,
        content: dict[str, object],
        content_hash: str,
        is_complete: bool,
    ) -> StudioStoryboard:
        result = await self._session.execute(
            insert(StudioStoryboard)
            .values(
                user_id=audio.user_id,
                product_id=audio.product_id,
                track_id=audio.track_id,
                audio_version_id=audio.id,
                timeline_id=timeline_id,
                parent_id=parent_id,
                origin=origin,
                version_number=version_number,
                schema_version=schema_version,
                content=content,
                content_hash=content_hash,
                is_complete=is_complete,
            )
            .returning(StudioStoryboard)
        )
        return result.scalar_one()

    async def set_current(self, audio_id: UUID, storyboard_id: UUID | None) -> None:
        await self._session.execute(
            update(StudioTrackAudio)
            .where(StudioTrackAudio.id == audio_id)
            .values(current_storyboard_id=storyboard_id)
            .execution_options(synchronize_session=False)
        )

    async def delete(self, storyboard_id: UUID, *, user_id: UUID, product_id: str) -> None:
        await self._session.execute(
            delete(StudioStoryboard).where(
                StudioStoryboard.id == storyboard_id,
                StudioStoryboard.user_id == user_id,
                StudioStoryboard.product_id == product_id,
            )
        )
