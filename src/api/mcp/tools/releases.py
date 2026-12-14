"""MCP tool for browsing Studio track release records."""

from __future__ import annotations

from typing import Annotated

from litestar.params import Parameter

from src.api.mcp.principal import McpPrincipal  # noqa: TC001 - read by Litestar at runtime
from src.api.mcp.tools._tool import (
    PageCursor,
    PageLimit,
    UUIDString,
    mcp_read_tool,
    uuid_argument,
)
from src.api.schemas.mcp_catalog import TrackReleasePage  # noqa: TC001 - read by Litestar at runtime
from src.api.services.mcp.catalog import StudioCatalogService  # noqa: TC001 - read by Litestar at runtime
from src.core.enums import StudioReleaseDestination  # noqa: TC001 - read by Litestar at runtime


@mcp_read_tool("list_releases")
async def list_releases(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    track_id: Annotated[
        UUIDString | None, Parameter(description="Only releases for this track UUID.")
    ] = None,
    project_id: Annotated[
        UUIDString | None, Parameter(description="Only releases for tracks in this project UUID.")
    ] = None,
    artist_id: Annotated[
        UUIDString | None,
        Parameter(description="Only releases for tracks associated with this artist UUID."),
    ] = None,
    destination: Annotated[
        StudioReleaseDestination | None,
        Parameter(description="One release destination to filter by."),
    ] = None,
    cursor: Annotated[
        PageCursor | None, Parameter(description="Opaque cursor from the previous page.")
    ] = None,
    limit: Annotated[PageLimit, Parameter(description="Page size, from 1 through 50.")] = 20,
) -> TrackReleasePage:
    """List release records in released-date order with optional catalog filters."""
    return await studio_catalog_service.list_releases(
        mcp_principal,
        track_id=None if track_id is None else uuid_argument(track_id, "track_id"),
        project_id=None if project_id is None else uuid_argument(project_id, "project_id"),
        artist_id=None if artist_id is None else uuid_argument(artist_id, "artist_id"),
        destination=destination,
        cursor=cursor,
        limit=limit,
    )
