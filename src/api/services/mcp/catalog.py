"""Read-only catalog operations exposed through Synthara's MCP server."""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, TypedDict
from urllib.parse import urlsplit
from uuid import UUID

import msgspec
from litestar.exceptions import NotAuthorizedException

from src.api.schemas.mcp import AccountSummary
from src.api.schemas.mcp_catalog import (
    AnalysisSection,
    ArtistDetail,
    ArtistItem,
    ArtistPage,
    ArtworkInfo,
    AudioVersionItem,
    LatestMemoryItem,
    LyricsSectionItem,
    LyricsVersionItem,
    MemoryItem,
    MemoryPage,
    PlanVersionItem,
    ProjectDetail,
    ProjectItem,
    ProjectPage,
    ProjectTrackItem,
    ReleaseKitSection,
    SearchHit,
    SearchResult,
    SunoSection,
    SunoSongItem,
    TrackDetail,
    TrackItem,
    TrackPage,
    TrackReleaseArtistRef,
    TrackReleaseItem,
    TrackReleasePage,
    TrackReleaseProjectRef,
    TrackReleaseSummary,
    TrackReleaseTrackRef,
)
from src.api.services.mcp.cursors import decode as decode_cursor
from src.api.services.mcp.cursors import encode as encode_cursor
from src.api.services.mcp.errors import BadToolRequest, InvalidToolCursor
from src.api.services.mcp.snippets import snippet
from src.core.audio_analysis import AudioAnalysisSection
from src.core.enums import (
    ReleaseKindArg,
    SearchKind,
    StudioDocumentKind,
    StudioMemoryStatus,
    StudioReleaseDestination,
    StudioReleaseKind,
    TrackInclude,
)
from src.studio.documents import LyricsDocument, PlanDocument, decode_stored
from src.studio.errors import StudioNotFound
from src.studio.renderers.base import RenderContext
from src.studio.renderers.projection import to_artist_render_input, to_renderable_plan
from src.studio.renderers.suno import SunoRenderer
from src.studio.services.artwork_reader import ArtworkFacts, ArtworkReader
from src.studio.services.mappers import require_current_rows

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.mcp.principal import McpPrincipal
    from src.db.models.studio import (
        StudioArtist,
        StudioArtistMemory,
        StudioDocumentVersion,
        StudioTrack,
        StudioTrackRelease,
    )
    from src.db.repositories.studio import (
        StudioArtistMemoryRepository,
        StudioArtistRepository,
        StudioProjectRepository,
        StudioTrackRepository,
    )
    from src.db.repositories.studio_search import StudioSearchRepository
    from src.db.repositories.studio_suno import StudioSunoRepository
    from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
    from src.db.repositories.studio_track_release import (
        ReleaseCatalogRow,
        StudioTrackReleaseRepository,
    )
    from src.db.repositories.user import UserRepository

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
MAX_PROJECT_TRACKS = 100
MAX_SUNO_SONGS = 20

SEARCH_KINDS: tuple[SearchKind, ...] = ("artist", "project", "track", "memory", "lyrics")
DEFAULT_TRACK_INCLUDES: tuple[TrackInclude, ...] = (
    "plan",
    "lyrics",
    "audio",
    "releases",
    "release_kit",
)


def _artwork_info(facts: ArtworkFacts | None) -> ArtworkInfo | None:
    """Map owner-scoped artwork resolution to MCP facts without an image locator."""
    if facts is None:
        return None
    width = facts.image.width
    height = facts.image.height
    if width is None or height is None:
        raise RuntimeError("resolved Studio artwork has unknown dimensions")
    return ArtworkInfo(
        source=facts.source,
        width=width,
        height=height,
        content_type=facts.image.content_type,
        distribution_ready=facts.distribution_ready,
    )


class _ReleaseSummaryFields(TypedDict):
    id: UUID
    destination: StudioReleaseDestination
    label: str | None
    url: str | None
    released_on: date | None
    audio_version_number: int | None
    external_id: str | None
    note: str | None
    created_at: datetime
    updated_at: datetime


def _release_summary_fields(
    release: StudioTrackRelease, audio_version_number: int | None
) -> _ReleaseSummaryFields:
    """Map the shared release fields returned by both catalog release views."""
    return {
        "id": release.id,
        "destination": StudioReleaseDestination(release.destination),
        "label": release.label,
        "url": release.url,
        "released_on": release.released_on,
        "audio_version_number": audio_version_number,
        "external_id": release.external_id,
        "note": release.note,
        "created_at": release.created_at,
        "updated_at": release.updated_at,
    }


def _page_size(limit: int | None) -> int:
    """Apply the catalog's shared page-size contract for direct service callers."""
    value = DEFAULT_PAGE_SIZE if limit is None else limit
    if not 1 <= value <= MAX_PAGE_SIZE:
        raise BadToolRequest(detail={"parameter": "limit"})
    return value


def _query_filter(query: str | None, *, parameter: str) -> str | None:
    if query is None:
        return None
    normalized_query = query.strip()
    if not 1 <= len(normalized_query) <= 100:
        raise BadToolRequest(detail={"parameter": parameter})
    return normalized_query


def _datetime_key(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise InvalidToolCursor() from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidToolCursor()
    return parsed


def _date_key(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise InvalidToolCursor() from exc


def _uuid_key(value: str) -> UUID:
    try:
        return UUID(value)
    except (TypeError, ValueError) as exc:
        raise InvalidToolCursor() from exc


class StudioCatalogService:
    """Map owner-scoped Studio repository rows to the MCP catalog contract."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        users: UserRepository,
        artists: StudioArtistRepository,
        memories: StudioArtistMemoryRepository,
        projects: StudioProjectRepository,
        tracks: StudioTrackRepository,
        track_audio: StudioTrackAudioRepository,
        releases: StudioTrackReleaseRepository,
        suno: StudioSunoRepository,
        search: StudioSearchRepository,
    ) -> None:
        self._session = session
        self._users = users
        self._artists = artists
        self._memories = memories
        self._projects = projects
        self._tracks = tracks
        self._track_audio = track_audio
        self._releases = releases
        self._suno = suno
        self._search = search

    async def account_summary(self, principal: McpPrincipal) -> AccountSummary:
        """The account's name and how much the studio holds."""
        user = await self._users.get_active_user_for_product(
            principal.user_id, product_id=principal.product_id
        )
        if user is None:
            raise NotAuthorizedException(detail="The account is not available")
        artists, projects, tracks = (
            await self._artists.count_for_owner(
                user_id=principal.user_id, product_id=principal.product_id
            ),
            await self._projects.count_for_owner(
                user_id=principal.user_id, product_id=principal.product_id
            ),
            await self._tracks.count_for_owner(
                user_id=principal.user_id, product_id=principal.product_id
            ),
        )
        return AccountSummary(
            display_name=user.display_name,
            product_id=principal.product_id,
            artists=artists,
            projects=projects,
            tracks=tracks,
        )

    async def list_artists(
        self, principal: McpPrincipal, *, cursor: str | None = None, limit: int | None = None
    ) -> ArtistPage:
        """List artists in newest-first order with active memory and project counts."""
        page_size = _page_size(limit)
        filters: dict[str, object] = {}
        cursor_keys = decode_cursor("list_artists", filters, cursor) if cursor else None
        cursor_ts = _datetime_key(cursor_keys[0]) if cursor_keys is not None else None
        cursor_id = _uuid_key(cursor_keys[1]) if cursor_keys is not None else None
        rows = await self._artists.list_page(
            user_id=principal.user_id,
            product_id=principal.product_id,
            limit=page_size,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
        )
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        artist_ids = [artist.id for artist in page_rows]
        memory_counts, project_counts = (
            await self._memories.count_active_by_artist(
                artist_ids, user_id=principal.user_id, product_id=principal.product_id
            ),
            await self._projects.count_by_artist(
                artist_ids, user_id=principal.user_id, product_id=principal.product_id
            ),
        )
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = encode_cursor(
                "list_artists", filters, [last.created_at.isoformat(), str(last.id)]
            )
        return ArtistPage(
            items=[
                ArtistItem(
                    id=artist.id,
                    name=artist.name,
                    style_tags=list(artist.style_tags),
                    active_memory_count=memory_counts.get(artist.id, 0),
                    project_count=project_counts.get(artist.id, 0),
                )
                for artist in page_rows
            ],
            limit=page_size,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    async def get_artist(self, principal: McpPrincipal, artist_id: UUID) -> ArtistDetail:
        """Read an artist's full profile and current active-memory and project totals."""
        artist = await self._artists.get(
            artist_id, user_id=principal.user_id, product_id=principal.product_id
        )
        if artist is None:
            raise StudioNotFound()
        active_memory_count, project_count, memories = await self._artist_totals(artist, principal)
        return ArtistDetail(
            id=artist.id,
            name=artist.name,
            persona=artist.persona,
            voice_notes=artist.voice_notes,
            default_language=artist.default_language,
            aesthetic_references=list(artist.aesthetic_references),
            style_tags=list(artist.style_tags),
            global_avoid=list(artist.global_avoid),
            has_default_suno_voice=artist.suno_voice_id is not None,
            active_memory_count=active_memory_count,
            latest_memories=[
                LatestMemoryItem(id=memory_id, title=title, occurred_on=occurred_on)
                for memory_id, title, occurred_on in memories
            ],
            project_count=project_count,
            created_at=artist.created_at,
            updated_at=artist.updated_at,
        )

    async def _artist_totals(
        self, artist: StudioArtist, principal: McpPrincipal
    ) -> tuple[int, int, Sequence[tuple[UUID, str, date | None]]]:
        count = await self._memories.count_active(
            artist.id, user_id=principal.user_id, product_id=principal.product_id
        )
        project_counts = await self._projects.count_by_artist(
            [artist.id], user_id=principal.user_id, product_id=principal.product_id
        )
        memories = await self._memories.latest_for_artist(
            artist.id, user_id=principal.user_id, product_id=principal.product_id, limit=10
        )
        return count, project_counts.get(artist.id, 0), memories

    async def list_artist_memories(
        self,
        principal: McpPrincipal,
        artist_id: UUID,
        *,
        query: str | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> MemoryPage:
        """List active memories in diary order, optionally matching title or body."""
        page_size = _page_size(limit)
        normalized_query = _query_filter(query, parameter="query")
        artist = await self._artists.get(
            artist_id, user_id=principal.user_id, product_id=principal.product_id
        )
        if artist is None:
            raise StudioNotFound()
        filters = {"artist_id": str(artist_id), "query": normalized_query}
        cursor_keys = decode_cursor("list_artist_memories", filters, cursor) if cursor else None
        cursor_occurred_on = (
            _date_key(cursor_keys[0]) if cursor_keys is not None and cursor_keys[0] else None
        )
        cursor_ts = _datetime_key(cursor_keys[1]) if cursor_keys is not None else None
        cursor_id = _uuid_key(cursor_keys[2]) if cursor_keys is not None else None
        rows = await self._memories.list_page(
            artist_id,
            user_id=principal.user_id,
            product_id=principal.product_id,
            status=StudioMemoryStatus.ACTIVE,
            limit=page_size,
            cursor_occurred_on=cursor_occurred_on,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
            query=normalized_query,
        )
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1]
            next_cursor = encode_cursor(
                "list_artist_memories",
                filters,
                [
                    "" if last.occurred_on is None else last.occurred_on.isoformat(),
                    last.created_at.isoformat(),
                    str(last.id),
                ],
            )
        return MemoryPage(
            items=[self._memory_item(memory) for memory in page_rows],
            limit=page_size,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    @staticmethod
    def _memory_item(memory: StudioArtistMemory) -> MemoryItem:
        return MemoryItem(
            id=memory.id,
            artist_id=memory.artist_id,
            title=memory.title,
            body=memory.body,
            occurred_on=memory.occurred_on,
            themes=list(memory.themes),
            imagery=list(memory.imagery),
            salience=memory.salience,
            created_at=memory.created_at,
        )

    async def list_projects(
        self,
        principal: McpPrincipal,
        *,
        artist_id: UUID | None = None,
        release_kind: ReleaseKindArg | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> ProjectPage:
        """List projects, optionally filtered by artist or release kind."""
        page_size = _page_size(limit)
        release_filter = None if release_kind is None else StudioReleaseKind(release_kind)
        filters = {
            "artist_id": None if artist_id is None else str(artist_id),
            "release_kind": release_kind,
        }
        cursor_keys = decode_cursor("list_projects", filters, cursor) if cursor else None
        cursor_ts = _datetime_key(cursor_keys[0]) if cursor_keys is not None else None
        cursor_id = _uuid_key(cursor_keys[1]) if cursor_keys is not None else None
        rows = await self._projects.list_catalog_page(
            user_id=principal.user_id,
            product_id=principal.product_id,
            limit=page_size,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
            artist_id=artist_id,
            release_kind=release_filter,
        )
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1][0].profile
            next_cursor = encode_cursor(
                "list_projects",
                filters,
                [last.created_at.isoformat(), str(last.library_project_id)],
            )
        return ProjectPage(
            items=[
                ProjectItem(
                    id=row.profile.library_project_id,
                    name=row.name,
                    release_kind=row.profile.release_kind,
                    artist_id=row.profile.artist_id,
                    artist_name=artist_name,
                    track_count=row.track_count,
                )
                for row, artist_name in page_rows
            ],
            limit=page_size,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    async def get_project(self, principal: McpPrincipal, project_id: UUID) -> ProjectDetail:
        """Read one project with its first one hundred tracks in position order."""
        row = await self._projects.get_catalog_row(
            project_id, user_id=principal.user_id, product_id=principal.product_id
        )
        if row is None:
            raise StudioNotFound()
        profile, name, description, _track_count, artist_name = row
        tracks = await self._tracks.list_for_project(
            project_id,
            user_id=principal.user_id,
            product_id=principal.product_id,
            limit=MAX_PROJECT_TRACKS + 1,
        )
        artwork_facts = await ArtworkReader(self._session).for_projects(
            [profile], user_id=principal.user_id, product_id=principal.product_id
        )
        return ProjectDetail(
            id=project_id,
            name=name,
            description=description,
            concept=profile.concept,
            release_kind=profile.release_kind,
            artist_id=profile.artist_id,
            artist_name=artist_name,
            artwork=_artwork_info(artwork_facts[profile.library_project_id]),
            tracks=[self._project_track(track) for track in tracks[:MAX_PROJECT_TRACKS]],
            tracks_truncated=len(tracks) > MAX_PROJECT_TRACKS,
        )

    @staticmethod
    def _project_track(track: StudioTrack) -> ProjectTrackItem:
        return ProjectTrackItem(
            id=track.id,
            title=track.title,
            position=track.position,
            has_audio=track.current_audio_version_id is not None,
        )

    async def list_tracks(
        self,
        principal: McpPrincipal,
        *,
        project_id: UUID | None = None,
        artist_id: UUID | None = None,
        query: str | None = None,
        has_audio: bool | None = None,
        released: bool | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> TrackPage:
        """List tracks newest first with optional project, artist, title, audio, and release filters."""
        page_size = _page_size(limit)
        normalized_query = _query_filter(query, parameter="query")
        filters = {
            "project_id": None if project_id is None else str(project_id),
            "artist_id": None if artist_id is None else str(artist_id),
            "query": normalized_query,
            "has_audio": has_audio,
            "released": released,
        }
        cursor_keys = decode_cursor("list_tracks", filters, cursor) if cursor else None
        cursor_ts = _datetime_key(cursor_keys[0]) if cursor_keys is not None else None
        cursor_id = _uuid_key(cursor_keys[1]) if cursor_keys is not None else None
        rows = await self._tracks.list_page_for_owner(
            user_id=principal.user_id,
            product_id=principal.product_id,
            limit=page_size,
            project_id=project_id,
            artist_id=artist_id,
            query=normalized_query,
            has_audio=has_audio,
            released=released,
            cursor_ts=cursor_ts,
            cursor_id=cursor_id,
        )
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        release_counts = await self._releases.count_by_track(
            [track.id for track, *_ in page_rows],
            user_id=principal.user_id,
            product_id=principal.product_id,
        )
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1][0]
            next_cursor = encode_cursor(
                "list_tracks", filters, [last.created_at.isoformat(), str(last.id)]
            )
        return TrackPage(
            items=[
                TrackItem(
                    id=track.id,
                    title=track.title,
                    project_id=track.library_project_id,
                    project_name=project_name,
                    artist_id=related_artist_id,
                    artist_name=artist_name,
                    position=track.position,
                    has_audio=track.current_audio_version_id is not None,
                    release_count=release_counts.get(track.id, 0),
                    created_at=track.created_at,
                )
                for track, project_name, artist_name, related_artist_id in page_rows
            ],
            limit=page_size,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    async def list_releases(
        self,
        principal: McpPrincipal,
        *,
        track_id: UUID | None = None,
        project_id: UUID | None = None,
        artist_id: UUID | None = None,
        destination: StudioReleaseDestination | None = None,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> TrackReleasePage:
        """List releases in released-date order with optional owner-scoped catalog filters."""
        page_size = _page_size(limit)
        filters: dict[str, object] = {
            "track_id": None if track_id is None else str(track_id),
            "project_id": None if project_id is None else str(project_id),
            "artist_id": None if artist_id is None else str(artist_id),
            "destination": None if destination is None else destination.value,
        }
        cursor_keys = decode_cursor("list_releases", filters, cursor) if cursor else None
        cursor_released_on: date | None = None
        cursor_is_undated = False
        cursor_created_at: datetime | None = None
        cursor_id: UUID | None = None
        if cursor_keys is not None:
            cursor_is_undated = cursor_keys[0] == ""
            if not cursor_is_undated:
                cursor_released_on = _date_key(cursor_keys[0])
            cursor_created_at = _datetime_key(cursor_keys[1])
            cursor_id = _uuid_key(cursor_keys[2])

        rows = await self._releases.list_page_for_owner(
            user_id=principal.user_id,
            product_id=principal.product_id,
            limit=page_size + 1,
            track_id=track_id,
            project_id=project_id,
            artist_id=artist_id,
            destination=destination,
            cursor_released_on=cursor_released_on,
            cursor_created_at=cursor_created_at,
            cursor_id=cursor_id,
        )
        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        next_cursor = None
        if has_more and page_rows:
            last = page_rows[-1].release
            next_cursor = encode_cursor(
                "list_releases",
                filters,
                [
                    "" if last.released_on is None else last.released_on.isoformat(),
                    last.created_at.isoformat(),
                    str(last.id),
                ],
            )
        return TrackReleasePage(
            items=[self._release_item(row) for row in page_rows],
            limit=page_size,
            has_more=has_more,
            next_cursor=next_cursor,
        )

    @staticmethod
    def _release_item(row: ReleaseCatalogRow) -> TrackReleaseItem:
        release = row.release
        return TrackReleaseItem(
            **_release_summary_fields(release, row.audio_version_number),
            track_id=release.track_id,
            track=TrackReleaseTrackRef(id=release.track_id, title=row.track_title),
            project=TrackReleaseProjectRef(id=row.project_id, name=row.project_name),
            artist=(
                None
                if row.artist_id is None or row.artist_name is None
                else TrackReleaseArtistRef(id=row.artist_id, name=row.artist_name)
            ),
        )

    async def get_track(
        self,
        principal: McpPrincipal,
        track_id: UUID,
        *,
        include: Sequence[TrackInclude] | None = None,
    ) -> TrackDetail:
        """Read a track and the requested plan, lyrics, audio, Suno, analysis, release and artwork data."""
        if include is not None and not include:
            raise BadToolRequest(detail={"parameter": "include"})
        included = tuple(dict.fromkeys(DEFAULT_TRACK_INCLUDES if include is None else include))
        found = await self._tracks.get_with_current_versions(
            track_id, user_id=principal.user_id, product_id=principal.product_id
        )
        if found is None:
            raise StudioNotFound()
        track, plan_row, lyrics_row = found
        plan_row, lyrics_row = require_current_rows(track, plan_row, lyrics_row)
        project = await self._projects.get_catalog_row(
            track.library_project_id,
            user_id=principal.user_id,
            product_id=principal.product_id,
        )
        if project is None:
            raise RuntimeError("Owned track references a missing Studio project")
        profile, project_name, _description, _count, artist_name = project
        artist = None
        if "suno" in included and profile.artist_id is not None:
            artist = await self._artists.get(
                profile.artist_id, user_id=principal.user_id, product_id=principal.product_id
            )

        plan = (
            decode_stored(StudioDocumentKind.PLAN, plan_row.schema_version, plan_row.content)
            if plan_row is not None
            else None
        )
        lyrics = (
            decode_stored(StudioDocumentKind.LYRICS, lyrics_row.schema_version, lyrics_row.content)
            if lyrics_row is not None
            else None
        )
        plan_item = (
            PlanVersionItem(
                version_number=plan_row.version_number,
                origin=plan_row.origin,
                created_at=plan_row.created_at,
                content=plan,
            )
            if "plan" in included and plan_row is not None and isinstance(plan, PlanDocument)
            else None
        )
        lyrics_item = (
            self._lyrics_item(lyrics_row, lyrics, plan)
            if "lyrics" in included
            and lyrics_row is not None
            and isinstance(lyrics, LyricsDocument)
            else None
        )
        audio_item = None
        audio_row = None
        audio_count = 0
        if "audio" in included or "analysis" in included:
            audio_result = await self._track_audio.current_for_track_with_count(
                track_id, user_id=principal.user_id, product_id=principal.product_id
            )
            if audio_result is not None:
                audio_row, audio_count = audio_result
        if "audio" in included and audio_row is not None:
            audio_item = AudioVersionItem(
                version_number=audio_row.version_number,
                label=audio_row.label,
                origin=audio_row.origin,
                duration_ms=audio_row.duration_ms,
                created_at=audio_row.created_at,
                version_count=audio_count,
            )

        suno_item = None
        if "suno" in included and isinstance(plan, PlanDocument):
            rendered = SunoRenderer().render(
                RenderContext(
                    plan=to_renderable_plan(plan),
                    lyrics=lyrics if isinstance(lyrics, LyricsDocument) else None,
                    artist=to_artist_render_input(artist),
                )
            )
            song_rows, songs_total = await self._suno.list_songs_for_track(
                track_id,
                user_id=principal.user_id,
                product_id=principal.product_id,
                limit=MAX_SUNO_SONGS,
            )
            suno_item = SunoSection(
                style=rendered.fields["style"].text,
                exclude=rendered.fields["exclude"].text,
                lyrics=rendered.fields["lyrics"].text,
                instrumental=rendered.instrumental,
                warnings=[warning.code for warning in rendered.warnings],
                plan_options=plan.suno,
                songs=[
                    SunoSongItem(
                        title=song_row.song.title,
                        status=song_row.song.status,
                        duration_ms=song_row.song.duration_ms,
                        song_url=self._https_url(song_row.song.song_url),
                        kept=song_row.kept,
                    )
                    for song_row in song_rows
                ],
                suno_songs_total=songs_total,
            )

        analysis_item = None
        if "analysis" in included and audio_row is not None:
            found_analysis, analysis = await self._track_audio.read_analysis(
                audio_row.id,
                user_id=principal.user_id,
                product_id=principal.product_id,
            )
            if found_analysis and analysis is not None:
                analysis_item = AnalysisSection(
                    bpm=None if analysis.bpm is None else float(analysis.bpm),
                    key=analysis.key,
                    time_signature=analysis.time_signature,
                    sections=msgspec.convert(analysis.sections, list[AudioAnalysisSection]),
                    partial=analysis.partial,
                )

        release_items = None
        if "releases" in included:
            release_rows = await self._releases.list_for_track(
                track_id, user_id=principal.user_id, product_id=principal.product_id
            )
            release_items = [
                TrackReleaseSummary(
                    **_release_summary_fields(
                        release, None if audio is None else audio.version_number
                    )
                )
                for release, audio in release_rows
            ]

        release_kit = None
        if "release_kit" in included:
            artwork_facts = await ArtworkReader(self._session).for_tracks(
                [track], user_id=principal.user_id, product_id=principal.product_id
            )
            release_kit = ReleaseKitSection(
                caption=track.caption,
                story=track.story,
                artwork=_artwork_info(artwork_facts[track.id]),
            )

        return TrackDetail(
            id=track.id,
            title=track.title,
            project_id=track.library_project_id,
            project_name=project_name,
            artist_id=profile.artist_id,
            artist_name=artist_name,
            position=track.position,
            included=list(included),
            plan=plan_item,
            lyrics=lyrics_item,
            audio=audio_item,
            suno=suno_item,
            analysis=analysis_item,
            releases=release_items,
            release_kit=release_kit,
        )

    @staticmethod
    def _lyrics_item(
        row: StudioDocumentVersion,
        lyrics: LyricsDocument,
        plan: PlanDocument | LyricsDocument | None,
    ) -> LyricsVersionItem:
        plan_sections = (
            {section.id: section for section in plan.sections}
            if isinstance(plan, PlanDocument)
            else {}
        )
        sections = []
        for section in lyrics.sections:
            plan_section = plan_sections.get(section.section_id)
            sections.append(
                LyricsSectionItem(
                    section_id=section.section_id,
                    kind=None if plan_section is None else plan_section.kind,
                    label=None if plan_section is None else plan_section.label,
                    lines=list(section.lines),
                )
            )
        return LyricsVersionItem(
            version_number=row.version_number,
            origin=row.origin,
            created_at=row.created_at,
            language=lyrics.language,
            line_syllables=lyrics.line_syllables,
            sections=sections,
        )

    @staticmethod
    def _https_url(value: str | None) -> str | None:
        if value is None:
            return None
        try:
            parsed = urlsplit(value)
        except ValueError:
            return None
        return value if parsed.scheme.lower() == "https" and parsed.hostname else None

    async def search_studio(
        self,
        principal: McpPrincipal,
        query: str,
        *,
        kinds: Sequence[SearchKind] | None = None,
        limit: int | None = None,
    ) -> SearchResult:
        """Search current Studio records by case-insensitive literal substring."""
        if kinds is not None and not kinds:
            raise BadToolRequest(detail={"parameter": "kinds"})
        normalized_query = query.strip()
        if not 2 <= len(normalized_query) <= 100:
            raise BadToolRequest(detail={"parameter": "query"})
        page_size = 5 if limit is None else limit
        if not 1 <= page_size <= 20:
            raise BadToolRequest(detail={"parameter": "limit"})
        requested = set(SEARCH_KINDS if kinds is None else kinds)
        hits: list[SearchHit] = []
        truncated_kinds: list[SearchKind] = []
        for kind in SEARCH_KINDS:
            if kind not in requested:
                continue
            rows = await self._search.search(
                kind,
                normalized_query,
                user_id=principal.user_id,
                product_id=principal.product_id,
                limit=page_size,
            )
            if len(rows) > page_size:
                truncated_kinds.append(kind)
            hits.extend(
                SearchHit(
                    kind=kind,
                    id=row.id,
                    title=row.title,
                    snippet=snippet(row.matched_text, normalized_query),
                    artist_id=row.artist_id,
                    project_id=row.project_id,
                    track_id=row.track_id,
                )
                for row in rows[:page_size]
            )
        return SearchResult(hits=hits, truncated_kinds=truncated_kinds, limit=page_size)
