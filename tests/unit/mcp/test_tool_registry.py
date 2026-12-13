"""The MCP tool registry keeps every internal read handler guarded and described."""

from __future__ import annotations

import msgspec
from litestar_mcp.mcp.executor import require_internal_dispatch

from src.api.mcp.guard import mcp_studio_guard, mcp_tool_rate_guard
from src.api.mcp.tools import mcp_tool_handlers
from src.api.schemas.mcp_catalog import ArtistPage, MemoryPage, ProjectPage, TrackPage
from src.core.config import Settings


def _settings(*, studio_enabled: bool) -> Settings:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        jwt_secret_key="mcp-catalog-unit-test-key-is-long-enough-000000000000",
    )
    return settings.model_copy(update={"studio_enabled": studio_enabled})


def test_registry_has_nine_tools_when_studio_is_enabled() -> None:
    handlers = mcp_tool_handlers(_settings(studio_enabled=True))

    assert [handler.opt["mcp_tool"] for handler in handlers] == [
        "get_account",
        "list_artists",
        "get_artist",
        "list_artist_memories",
        "list_projects",
        "get_project",
        "list_tracks",
        "get_track",
        "search_studio",
    ]
    for handler in handlers:
        guards = handler.guards or ()
        assert handler.opt["mcp_read_only"] is True
        assert handler.include_in_schema is False
        assert next(iter(handler.paths)).startswith("/_mcp/")
        assert handler.fn.__doc__ is not None and len(handler.fn.__doc__) >= 60
        assert require_internal_dispatch in guards
        assert mcp_tool_rate_guard in guards
        if handler.opt["mcp_tool"] != "get_account":
            assert mcp_studio_guard in guards


def test_catalog_pages_have_the_shared_page_shape() -> None:
    for page in (ArtistPage, MemoryPage, ProjectPage, TrackPage):
        assert {field.name for field in msgspec.structs.fields(page)} >= {
            "items",
            "limit",
            "has_more",
            "next_cursor",
        }


def test_registry_only_keeps_get_account_when_studio_is_disabled() -> None:
    handlers = mcp_tool_handlers(_settings(studio_enabled=False))

    assert [handler.opt["mcp_tool"] for handler in handlers] == ["get_account"]
