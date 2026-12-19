"""Owner-scoped substring search over the current Studio catalog."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, case, func, literal_column, select, true

from src.core.enums import SearchKind, StudioDocumentKind, StudioMemoryStatus
from src.db.like import ilike_contains
from src.db.models.library import LibraryProject
from src.db.models.studio import (
    StudioArtist,
    StudioArtistMemory,
    StudioDocumentVersion,
    StudioProjectProfile,
    StudioTrack,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from uuid import UUID

    from sqlalchemy import Select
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


def _artist_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    name_match = ilike_contains(StudioArtist.name, pattern)
    matched = case((name_match, StudioArtist.name), else_=StudioArtist.persona)
    return (
        select(
            StudioArtist.id.label("id"),
            StudioArtist.name.label("title"),
            matched.label("matched_text"),
            StudioArtist.id.label("artist_id"),
        )
        .where(
            StudioArtist.user_id == user_id,
            StudioArtist.product_id == product_id,
            name_match | ilike_contains(StudioArtist.persona, pattern),
        )
        .order_by(StudioArtist.created_at.desc(), StudioArtist.id.desc())
    )


def _project_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    name_match = ilike_contains(LibraryProject.name, pattern)
    matched = case((name_match, LibraryProject.name), else_=StudioProjectProfile.concept)
    return (
        select(
            StudioProjectProfile.library_project_id.label("id"),
            LibraryProject.name.label("title"),
            matched.label("matched_text"),
            StudioProjectProfile.artist_id.label("artist_id"),
            StudioProjectProfile.library_project_id.label("project_id"),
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
            name_match | ilike_contains(StudioProjectProfile.concept, pattern),
        )
        .order_by(
            StudioProjectProfile.created_at.desc(),
            StudioProjectProfile.library_project_id.desc(),
        )
    )


def _track_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    title_match = ilike_contains(StudioTrack.title, pattern)
    caption_match = ilike_contains(StudioTrack.caption, pattern)
    story_match = ilike_contains(StudioTrack.story, pattern)
    matched = case(
        (title_match, StudioTrack.title),
        (caption_match, StudioTrack.caption),
        else_=StudioTrack.story,
    )
    return (
        select(
            StudioTrack.id.label("id"),
            StudioTrack.title.label("title"),
            matched.label("matched_text"),
            StudioProjectProfile.artist_id.label("artist_id"),
            StudioTrack.library_project_id.label("project_id"),
            StudioTrack.id.label("track_id"),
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
            title_match | caption_match | story_match,
        )
        .order_by(StudioTrack.created_at.desc(), StudioTrack.id.desc())
    )


def _memory_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
    title_match = ilike_contains(StudioArtistMemory.title, pattern)
    matched = case((title_match, StudioArtistMemory.title), else_=StudioArtistMemory.body)
    return (
        select(
            StudioArtistMemory.id.label("id"),
            StudioArtistMemory.title.label("title"),
            matched.label("matched_text"),
            StudioArtistMemory.artist_id.label("artist_id"),
        )
        .where(
            StudioArtistMemory.user_id == user_id,
            StudioArtistMemory.product_id == product_id,
            StudioArtistMemory.status == StudioMemoryStatus.ACTIVE.value,
            title_match | ilike_contains(StudioArtistMemory.body, pattern),
        )
        .order_by(StudioArtistMemory.created_at.desc(), StudioArtistMemory.id.desc())
    )


def _lyrics_statement(pattern: str, user_id: UUID, product_id: str) -> Select[*tuple[Any, ...]]:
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
        .where(ilike_contains(lyric_text, pattern))
        .limit(1)
        .lateral("matched_lyrics")
    )
    return (
        select(
            StudioTrack.id.label("id"),
            StudioTrack.title.label("title"),
            first_match.c.text.label("matched_text"),
            StudioProjectProfile.artist_id.label("artist_id"),
            StudioTrack.library_project_id.label("project_id"),
            StudioTrack.id.label("track_id"),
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


_KIND_QUERIES: Mapping[SearchKind, Callable[[str, UUID, str], Select[*tuple[Any, ...]]]] = (
    MappingProxyType(
        {
            "artist": _artist_statement,
            "project": _project_statement,
            "track": _track_statement,
            "memory": _memory_statement,
            "lyrics": _lyrics_statement,
        }
    )
)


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
        builder = _KIND_QUERIES.get(kind)
        if builder is None:
            raise ValueError(f"Unsupported search kind: {kind!r}")
        rows = (
            await self._session.execute(builder(pattern, user_id, product_id).limit(limit + 1))
        ).all()
        return [SearchRow(**row._mapping) for row in rows]
