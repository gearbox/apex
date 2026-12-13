"""MCP tools for Studio artists and their memories."""

from __future__ import annotations

from typing import Annotated

from litestar.params import Parameter

from src.api.mcp.principal import McpPrincipal  # noqa: TC001 - read by Litestar at runtime
from src.api.mcp.tools._tool import mcp_read_tool, uuid_argument
from src.api.schemas.mcp_catalog import (  # noqa: TC001 - read by Litestar at runtime
    ArtistDetail,
    ArtistPage,
    MemoryPage,
)
from src.api.services.mcp.catalog import StudioCatalogService  # noqa: TC001 - read by Litestar at runtime


@mcp_read_tool("list_artists")
async def list_artists(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    cursor: Annotated[
        str | None, Parameter(description="Opaque cursor from the previous page.", max_length=4096)
    ] = None,
    limit: Annotated[int, Parameter(description="Page size, from 1 through 50.", ge=1, le=50)] = 20,
) -> ArtistPage:
    """List your Studio artists with style tags and active memory and project counts. Use this to browse artists before get_artist; continue a longer list with next_cursor."""
    return await studio_catalog_service.list_artists(mcp_principal, cursor=cursor, limit=limit)


@mcp_read_tool("get_artist")
async def get_artist(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    artist_id: Annotated[
        str,
        Parameter(
            description="The UUID of the artist returned by list_artists.",
            schema_extra={"format": "uuid"},
        ),
    ],
) -> ArtistDetail:
    """Read one artist's full profile and recent active-memory titles. Use this instead of list_artist_memories when you need profile details or only a memory count."""
    return await studio_catalog_service.get_artist(
        mcp_principal, uuid_argument(artist_id, "artist_id")
    )


@mcp_read_tool("list_artist_memories")
async def list_artist_memories(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    artist_id: Annotated[
        str,
        Parameter(
            description="The UUID of the artist whose memories should be listed.",
            schema_extra={"format": "uuid"},
        ),
    ],
    search_query: Annotated[
        str | None,
        Parameter(
            query="query",
            description="Optional literal, case-insensitive match in memory title or body.",
            min_length=1,
            max_length=100,
        ),
    ] = None,
    cursor: Annotated[
        str | None, Parameter(description="Opaque cursor from the previous page.", max_length=4096)
    ] = None,
    limit: Annotated[int, Parameter(description="Page size, from 1 through 50.", ge=1, le=50)] = 20,
) -> MemoryPage:
    """List active memories for an artist in diary order, optionally searching title or body. Use get_artist for profile details; continue a longer list with next_cursor."""
    return await studio_catalog_service.list_artist_memories(
        mcp_principal,
        uuid_argument(artist_id, "artist_id"),
        query=search_query,
        cursor=cursor,
        limit=limit,
    )
