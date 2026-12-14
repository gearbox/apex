"""The configured MCP tool routes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.api.mcp.tools.account import get_account

if TYPE_CHECKING:
    from litestar.handlers import HTTPRouteHandler

    from src.core.config import Settings


def mcp_tool_handlers(settings: Settings) -> tuple[HTTPRouteHandler, ...]:
    """Return account access and, when enabled, the Studio catalog tools."""
    from src.api.mcp.tools.artists import get_artist, list_artist_memories, list_artists
    from src.api.mcp.tools.projects import get_project, list_projects
    from src.api.mcp.tools.releases import list_releases
    from src.api.mcp.tools.search import search_studio
    from src.api.mcp.tools.tracks import get_track, list_tracks

    handlers: tuple[HTTPRouteHandler, ...] = (get_account,)
    if settings.studio_enabled:
        handlers += (
            list_artists,
            get_artist,
            list_artist_memories,
            list_projects,
            get_project,
            list_tracks,
            get_track,
            list_releases,
            search_studio,
        )
    return handlers
