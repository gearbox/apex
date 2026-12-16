"""MCP tools for Studio tracks."""

from __future__ import annotations

from typing import Annotated

import msgspec
from litestar.params import Parameter

from src.api.mcp.principal import McpPrincipal  # noqa: TC001 - read by Litestar at runtime
from src.api.mcp.tools._tool import (
    ListQuery,
    PageCursor,
    PageLimit,
    UUIDString,
    mcp_read_tool,
    uuid_argument,
)
from src.api.schemas.mcp_catalog import (  # noqa: TC001 - read by Litestar at runtime
    TrackDetail,
    TrackPage,
)
from src.api.services.mcp.catalog import StudioCatalogService  # noqa: TC001 - read by Litestar at runtime
from src.core.enums import TrackInclude

TrackSections = Annotated[list[TrackInclude], msgspec.Meta(min_length=1, max_length=7)]


@mcp_read_tool("list_tracks")
async def list_tracks(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    project_id: Annotated[
        UUIDString | None, Parameter(description="Only tracks in this project UUID.")
    ] = None,
    artist_id: Annotated[
        UUIDString | None,
        Parameter(description="Only tracks in projects associated with this artist UUID."),
    ] = None,
    title_query: Annotated[
        ListQuery | None,
        Parameter(query="query", description="Optional literal, case-insensitive title match."),
    ] = None,
    has_audio: Annotated[
        bool | None, Parameter(description="Filter for tracks with or without current audio.")
    ] = None,
    released: Annotated[
        bool | None, Parameter(description="Filter for tracks with or without a release record.")
    ] = None,
    cursor: Annotated[
        PageCursor | None, Parameter(description="Opaque cursor from the previous page.")
    ] = None,
    limit: Annotated[PageLimit, Parameter(description="Page size, from 1 through 50.")] = 20,
) -> TrackPage:
    """List track summaries with optional project, artist, title, current-audio, and release filters. Use get_track for track sections; continue a longer list with next_cursor."""
    return await studio_catalog_service.list_tracks(
        mcp_principal,
        project_id=None if project_id is None else uuid_argument(project_id, "project_id"),
        artist_id=None if artist_id is None else uuid_argument(artist_id, "artist_id"),
        query=title_query,
        has_audio=has_audio,
        released=released,
        cursor=cursor,
        limit=limit,
    )


@mcp_read_tool("get_track")
async def get_track(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    track_id: Annotated[
        UUIDString, Parameter(description="The UUID of the track returned by list_tracks.")
    ],
    include: Annotated[
        TrackSections | None,
        Parameter(
            description="Choose 1-7 sections: plan, lyrics, audio, suno, analysis, releases, and release_kit. Omit for plan, lyrics, audio, releases, and release_kit."
        ),
    ] = None,
) -> TrackDetail:
    """Read one track and selected sections; by default include plan, lyrics, audio, releases, and release_kit. Use list_tracks for summaries and filtering."""
    return await studio_catalog_service.get_track(
        mcp_principal, uuid_argument(track_id, "track_id"), include=include
    )
