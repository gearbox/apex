"""Owner-scoped substring search over the current Studio catalog."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import and_, case, func, literal_column, select, true

from src.core.enums import StudioMemoryStatus
from src.db.like import escape_like
from src.db.models.library import LibraryProject
from src.db.models.studio import (
    StudioArtist,
    StudioArtistMemory,
    StudioDocumentVersion,
    StudioProjectProfile,
    StudioTrack,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class SearchRow:
    """A matched catalog row; ``matched_text`` is consumed only for the snippet."""

    id: UUID
    title: str
    matched_text: str
    artist_id: UUID | None = None
    project_id: UUID | None = None
    track_id: UUID | None = None


class StudioSearchRepository:
    """Search Studio data with user and product predicates on each catalog row."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def search(
        self,
        kind: str,
        pattern: str,
        *,
        user_id: UUID,
        product_id: str,
        limit: int,
    ) -> Sequence[SearchRow]:
        """Return up to ``limit + 1`` matches, newest first, for one fixed catalog kind."""
        escaped_pattern = f"%{escape_like(pattern)}%"
        if kind == "artist":
            name_match = StudioArtist.name.ilike(escaped_pattern, escape="\\")
            matched = case((name_match, StudioArtist.name), else_=StudioArtist.persona)
            statement = (
                select(StudioArtist.id, StudioArtist.name, matched)
                .where(
                    StudioArtist.user_id == user_id,
                    StudioArtist.product_id == product_id,
                    name_match | StudioArtist.persona.ilike(escaped_pattern, escape="\\"),
                )
                .order_by(StudioArtist.created_at.desc(), StudioArtist.id.desc())
            )
        elif kind == "project":
            name_match = LibraryProject.name.ilike(escaped_pattern, escape="\\")
            matched = case((name_match, LibraryProject.name), else_=StudioProjectProfile.concept)
            statement = (
                select(
                    StudioProjectProfile.library_project_id,
                    LibraryProject.name,
                    matched,
                    StudioProjectProfile.artist_id,
                )
                .join(
                    LibraryProject,
                    and_(
                        LibraryProject.id == StudioProjectProfile.library_project_id,
                        LibraryProject.user_id == user_id,
                        LibraryProject.product_id == product_id,
                    ),
                )
                .where(
                    StudioProjectProfile.user_id == user_id,
                    StudioProjectProfile.product_id == product_id,
                    name_match | StudioProjectProfile.concept.ilike(escaped_pattern, escape="\\"),
                )
                .order_by(
                    StudioProjectProfile.created_at.desc(),
                    StudioProjectProfile.library_project_id.desc(),
                )
            )
        elif kind == "track":
            statement = (
                select(
                    StudioTrack.id,
                    StudioTrack.title,
                    StudioTrack.title,
                    StudioProjectProfile.artist_id,
                    StudioTrack.library_project_id,
                )
                .join(
                    StudioProjectProfile,
                    and_(
                        StudioProjectProfile.library_project_id == StudioTrack.library_project_id,
                        StudioProjectProfile.user_id == user_id,
                        StudioProjectProfile.product_id == product_id,
                    ),
                )
                .where(
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                    StudioTrack.title.ilike(escaped_pattern, escape="\\"),
                )
                .order_by(StudioTrack.created_at.desc(), StudioTrack.id.desc())
            )
        elif kind == "memory":
            title_match = StudioArtistMemory.title.ilike(escaped_pattern, escape="\\")
            matched = case((title_match, StudioArtistMemory.title), else_=StudioArtistMemory.body)
            statement = (
                select(
                    StudioArtistMemory.id,
                    StudioArtistMemory.title,
                    matched,
                    StudioArtistMemory.artist_id,
                )
                .where(
                    StudioArtistMemory.user_id == user_id,
                    StudioArtistMemory.product_id == product_id,
                    StudioArtistMemory.status == StudioMemoryStatus.ACTIVE.value,
                    title_match | StudioArtistMemory.body.ilike(escaped_pattern, escape="\\"),
                )
                .order_by(StudioArtistMemory.created_at.desc(), StudioArtistMemory.id.desc())
            )
        elif kind == "lyrics":
            lyric_values = (
                func.jsonb_path_query(
                    StudioDocumentVersion.content,
                    literal_column("'$.sections[*].lines[*].text'::jsonpath"),
                )
                .table_valued("value")
                .render_derived()
            )
            lyric_text = lyric_values.c.value.op("#>>")(literal_column("'{}'"))
            first_match = (
                select(lyric_text.label("text"))
                .select_from(lyric_values)
                .where(lyric_text.ilike(escaped_pattern, escape="\\"))
                .limit(1)
                .lateral("matched_lyrics")
            )
            statement = (
                select(
                    StudioTrack.id,
                    StudioTrack.title,
                    first_match.c.text,
                    StudioProjectProfile.artist_id,
                    StudioTrack.library_project_id,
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
                    StudioDocumentVersion,
                    and_(
                        StudioDocumentVersion.id == StudioTrack.current_lyrics_version_id,
                        StudioDocumentVersion.track_id == StudioTrack.id,
                        StudioDocumentVersion.user_id == user_id,
                        StudioDocumentVersion.product_id == product_id,
                        StudioDocumentVersion.kind == "lyrics",
                    ),
                )
                .join(first_match, true())
                .where(
                    StudioTrack.user_id == user_id,
                    StudioTrack.product_id == product_id,
                )
                .order_by(StudioTrack.created_at.desc(), StudioTrack.id.desc())
            )
        else:
            raise ValueError(f"Unknown Studio search kind: {kind}")

        rows = (await self._session.execute(statement.limit(limit + 1))).all()
        if kind == "artist":
            return [
                SearchRow(id=row[0], title=row[1], matched_text=row[2], artist_id=row[0])
                for row in rows
            ]
        if kind == "project":
            return [
                SearchRow(
                    id=row[0],
                    title=row[1],
                    matched_text=row[2],
                    artist_id=row[3],
                    project_id=row[0],
                )
                for row in rows
            ]
        if kind == "track":
            return [
                SearchRow(
                    id=row[0],
                    title=row[1],
                    matched_text=row[2],
                    artist_id=row[3],
                    project_id=row[4],
                    track_id=row[0],
                )
                for row in rows
            ]
        if kind == "memory":
            return [
                SearchRow(id=row[0], title=row[1], matched_text=row[2], artist_id=row[3])
                for row in rows
            ]
        return [
            SearchRow(
                id=row[0],
                title=row[1],
                matched_text=row[2],
                artist_id=row[3],
                project_id=row[4],
                track_id=row[0],
            )
            for row in rows
        ]
