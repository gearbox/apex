"""MCP tools for Studio projects."""

from __future__ import annotations

from typing import Annotated, Literal

from litestar.params import Parameter

from src.api.mcp.principal import McpPrincipal  # noqa: TC001 - read by Litestar at runtime
from src.api.mcp.tools._tool import mcp_read_tool, uuid_argument
from src.api.schemas.mcp_catalog import ProjectDetail, ProjectPage  # noqa: TC001 - read by Litestar at runtime
from src.api.services.mcp.catalog import StudioCatalogService  # noqa: TC001 - read by Litestar at runtime


@mcp_read_tool("list_projects")
async def list_projects(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    artist_id: Annotated[
        str | None,
        Parameter(
            description="Only projects associated with this artist UUID.",
            schema_extra={"format": "uuid"},
        ),
    ] = None,
    release_kind: Annotated[
        Literal["single", "ep", "album"] | None,
        Parameter(description="Filter by single, EP, or album."),
    ] = None,
    cursor: Annotated[
        str | None, Parameter(description="Opaque cursor from the previous page.", max_length=4096)
    ] = None,
    limit: Annotated[int, Parameter(description="Page size, from 1 through 50.", ge=1, le=50)] = 20,
) -> ProjectPage:
    """List your Studio projects and their artist and track counts. Use get_project for a description, concept, and ordered track list; continue a longer list with next_cursor."""
    return await studio_catalog_service.list_projects(
        mcp_principal,
        artist_id=None if artist_id is None else uuid_argument(artist_id, "artist_id"),
        release_kind=release_kind,
        cursor=cursor,
        limit=limit,
    )


@mcp_read_tool("get_project")
async def get_project(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    project_id: Annotated[
        str,
        Parameter(
            description="The UUID of the project returned by list_projects.",
            schema_extra={"format": "uuid"},
        ),
    ],
) -> ProjectDetail:
    """Read one project's description, release concept, artist, and tracks in position order. Use list_projects when you only need project summaries or want to filter by artist."""
    return await studio_catalog_service.get_project(
        mcp_principal, uuid_argument(project_id, "project_id")
    )
