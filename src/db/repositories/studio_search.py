"""Owner-scoped substring search over the current Studio catalog."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, case, func, literal_column, select, true

from src.core.enums import StudioDocumentKind, StudioMemoryStatus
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
    from collections.abc import Callable, Sequence
    from uuid import UUID

    from sqlalchemy import Row, Select
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.core.enums import SearchKind


@dataclass(frozen=True, slots=True)
class SearchRow:
    """A matched catalog row; ``matched_text`` is consumed only for the snippet."""

    id: UUID
    title: str
    matched_text: str
    artist_id: UUID | None = None
    project_id: UUID | None = None
    track_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class _KindQuery:
    """A search kind's SQL builder and row mapper."""

    _build_statement: Callable[[str, UUID, str], Select[*tuple[Any, ...]]]
    _map_row: Callable[[Row[*tuple[Any, ...]]], SearchRow]

    def statement(self, pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
        """Build this kind's owner-scoped search statement."""
        return self._build_statement(pattern, user_id, product_id)

    def to_row(self, row: Row[*tuple[Any, ...]]) -> SearchRow:
        """Map one SQL row to the common search result shape."""
        return self._map_row(row)


def _artist_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    escaped_pattern = f"%{escape_like(pattern)}%"
    name_match = StudioArtist.name.ilike(escaped_pattern, escape="\\")
    matched = case((name_match, StudioArtist.name), else_=StudioArtist.persona)
    return (
        select(StudioArtist.id, StudioArtist.name, matched)
        .where(
            StudioArtist.user_id == user_id,
            StudioArtist.product_id == product_id,
            name_match | StudioArtist.persona.ilike(escaped_pattern, escape="\\"),
        )
        .order_by(StudioArtist.created_at.desc(), StudioArtist.id.desc())
    )


def _project_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    escaped_pattern = f"%{escape_like(pattern)}%"
    name_match = LibraryProject.name.ilike(escaped_pattern, escape="\\")
    matched = case((name_match, LibraryProject.name), else_=StudioProjectProfile.concept)
    return (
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


def _track_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    escaped_pattern = f"%{escape_like(pattern)}%"
    return (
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


def _memory_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    escaped_pattern = f"%{escape_like(pattern)}%"
    title_match = StudioArtistMemory.title.ilike(escaped_pattern, escape="\\")
    matched = case((title_match, StudioArtistMemory.title), else_=StudioArtistMemory.body)
    return (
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


def _lyrics_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    escaped_pattern = f"%{escape_like(pattern)}%"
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
    return (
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
                StudioDocumentVersion.kind == StudioDocumentKind.LYRICS.value,
            ),
        )
        .join(first_match, true())
        .where(
            StudioTrack.user_id == user_id,
            StudioTrack.product_id == product_id,
        )
        .order_by(StudioTrack.created_at.desc(), StudioTrack.id.desc())
    )


def _artist_row(row: Row[*tuple[Any, ...]]) -> SearchRow:
    return SearchRow(id=row[0], title=row[1], matched_text=row[2], artist_id=row[0])


def _project_row(row: Row[*tuple[Any, ...]]) -> SearchRow:
    return SearchRow(
        id=row[0],
        title=row[1],
        matched_text=row[2],
        artist_id=row[3],
        project_id=row[0],
    )


def _track_row(row: Row[*tuple[Any, ...]]) -> SearchRow:
    return SearchRow(
        id=row[0],
        title=row[1],
        matched_text=row[2],
        artist_id=row[3],
        project_id=row[4],
        track_id=row[0],
    )


def _memory_row(row: Row[*tuple[Any, ...]]) -> SearchRow:
    return SearchRow(id=row[0], title=row[1], matched_text=row[2], artist_id=row[3])


def _lyrics_row(row: Row[*tuple[Any, ...]]) -> SearchRow:
    return SearchRow(
        id=row[0],
        title=row[1],
        matched_text=row[2],
        artist_id=row[3],
        project_id=row[4],
        track_id=row[0],
    )


_KIND_QUERIES: dict[SearchKind, _KindQuery] = {
    "artist": _KindQuery(_artist_statement, _artist_row),
    "project": _KindQuery(_project_statement, _project_row),
    "track": _KindQuery(_track_statement, _track_row),
    "memory": _KindQuery(_memory_statement, _memory_row),
    "lyrics": _KindQuery(_lyrics_statement, _lyrics_row),
}


class StudioSearchRepository:
    """Search Studio data with user and product predicates on each catalog row."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def search(
        self,
        kind: SearchKind,
        pattern: str,
        *,
        user_id: UUID,
        product_id: str,
        limit: int,
    ) -> Sequence[SearchRow]:
        """Return up to ``limit + 1`` matches, newest first, for one fixed catalog kind."""
        query = _KIND_QUERIES[kind]
        rows = (
            await self._session.execute(
                query.statement(pattern, user_id, product_id).limit(limit + 1)
            )
        ).all()
        return [query.to_row(row) for row in rows]
