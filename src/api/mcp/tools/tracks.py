"""MCP tools for Studio tracks."""

from __future__ import annotations

from typing import Annotated, Literal

from litestar.params import Parameter

from src.api.mcp.principal import McpPrincipal  # noqa: TC001 - read by Litestar at runtime
from src.api.mcp.tools._tool import mcp_read_tool, uuid_argument
from src.api.schemas.mcp_catalog import TrackDetail, TrackPage  # noqa: TC001 - read by Litestar at runtime
from src.api.services.mcp.catalog import StudioCatalogService  # noqa: TC001 - read by Litestar at runtime

TrackSection = Literal["plan", "lyrics", "audio", "suno", "analysis"]


@mcp_read_tool("list_tracks")
async def list_tracks(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    project_id: Annotated[
        str | None,
        Parameter(description="Only tracks in this project UUID.", schema_extra={"format": "uuid"}),
    ] = None,
    artist_id: Annotated[
        str | None,
        Parameter(
            description="Only tracks in projects associated with this artist UUID.",
            schema_extra={"format": "uuid"},
        ),
    ] = None,
    title_query: Annotated[
        str | None,
        Parameter(
            query="query",
            description="Optional literal, case-insensitive title match.",
            min_length=1,
            max_length=100,
        ),
    ] = None,
    has_audio: Annotated[
        bool | None, Parameter(description="Filter for tracks with or without current audio.")
    ] = None,
    cursor: Annotated[
        str | None, Parameter(description="Opaque cursor from the previous page.", max_length=4096)
    ] = None,
    limit: Annotated[int, Parameter(description="Page size, from 1 through 50.", ge=1, le=50)] = 20,
) -> TrackPage:
    """List track summaries with optional project, artist, title, and current-audio filters. Use get_track for the current plan, lyrics, audio, Suno, or analysis; continue a longer list with next_cursor."""
    return await studio_catalog_service.list_tracks(
        mcp_principal,
        project_id=None if project_id is None else uuid_argument(project_id, "project_id"),
        artist_id=None if artist_id is None else uuid_argument(artist_id, "artist_id"),
        query=title_query,
        has_audio=has_audio,
        cursor=cursor,
        limit=limit,
    )


@mcp_read_tool("get_track")
async def get_track(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    track_id: Annotated[
        str,
        Parameter(
            description="The UUID of the track returned by list_tracks.",
            schema_extra={"format": "uuid"},
        ),
    ],
    include: Annotated[
        list[TrackSection] | None,
        Parameter(description="Sections to include: plan, lyrics, audio, suno, or analysis."),
    ] = None,
) -> TrackDetail:
    """Read one track and selected current sections; by default include plan, lyrics, and audio. Use list_tracks for summaries and filtering."""
    return await studio_catalog_service.get_track(
        mcp_principal, uuid_argument(track_id, "track_id"), include=include
    )
