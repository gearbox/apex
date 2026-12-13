"""MCP tool for searching across current Studio catalog content."""

from __future__ import annotations

from typing import Annotated, Literal

import msgspec
from litestar.params import Parameter

from src.api.mcp.principal import McpPrincipal  # noqa: TC001 - read by Litestar at runtime
from src.api.mcp.tools._tool import SearchLimit, SearchQuery, mcp_read_tool
from src.api.schemas.mcp_catalog import SearchResult  # noqa: TC001 - read by Litestar at runtime
from src.api.services.mcp.catalog import StudioCatalogService  # noqa: TC001 - read by Litestar at runtime

SearchKind = Literal["artist", "project", "track", "memory", "lyrics"]
SearchKinds = Annotated[list[SearchKind], msgspec.Meta(min_length=1, max_length=5)]


@mcp_read_tool("search_studio")
async def search_studio(
    mcp_principal: McpPrincipal,
    studio_catalog_service: StudioCatalogService,
    search_query: Annotated[
        SearchQuery,
        Parameter(
            query="query",
            description="Case-insensitive substring to find, 2 to 100 characters.",
        ),
    ],
    kinds: Annotated[
        SearchKinds | None,
        Parameter(
            description="Choose at least one kind: artist, project, track, memory, or lyrics. Omit to search all five."
        ),
    ] = None,
    limit: Annotated[
        SearchLimit, Parameter(description="Maximum matches per kind, from 1 through 20.")
    ] = 5,
) -> SearchResult:
    """Search artist, project, track, active-memory, and current-lyrics text. Use list tools to browse or filter a single kind; each result includes its type and a short snippet."""
    return await studio_catalog_service.search_studio(
        mcp_principal, search_query, kinds=kinds, limit=limit
    )
