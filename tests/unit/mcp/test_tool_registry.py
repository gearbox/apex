"""The MCP tool registry keeps every internal read handler guarded and described."""

from __future__ import annotations

from typing import Annotated, get_args, get_origin, get_type_hints

import msgspec
import pytest
from litestar.params import ParameterKwarg
from litestar_mcp.mcp.executor import require_internal_dispatch

from src.api.mcp.guard import mcp_studio_guard, mcp_tool_rate_guard
from src.api.mcp.tools import mcp_tool_handlers
from src.api.mcp.tools.search import SearchKinds
from src.api.mcp.tools.tracks import TrackSections
from src.api.schemas.mcp_catalog import (
    ArtistPage,
    MemoryPage,
    ProjectPage,
    TrackPage,
    TrackReleasePage,
)
from src.core.config import Settings
from src.core.enums import (
    ReleaseKindArg,
    SearchKind,
    StudioReleaseDestination,
    StudioReleaseKind,
    TrackInclude,
)

_UUID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


def _settings(*, studio_enabled: bool) -> Settings:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        jwt_secret_key="mcp-catalog-unit-test-key-is-long-enough-000000000000",
    )
    return settings.model_copy(update={"studio_enabled": studio_enabled})


def test_registry_has_ten_tools_when_studio_is_enabled() -> None:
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
        "list_releases",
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
    for page in (ArtistPage, MemoryPage, ProjectPage, TrackPage, TrackReleasePage):
        assert {field.name for field in msgspec.structs.fields(page)} >= {
            "items",
            "limit",
            "has_more",
            "next_cursor",
        }


def test_tool_choice_literals_match_core_enums() -> None:
    assert get_args(get_args(get_args(SearchKinds)[0])[0]) == get_args(SearchKind)
    assert get_args(get_args(get_args(TrackSections)[0])[0]) == get_args(TrackInclude)
    assert set(get_args(ReleaseKindArg)) == {kind.value for kind in StudioReleaseKind}
    release_handler = next(
        handler
        for handler in mcp_tool_handlers(_settings(studio_enabled=True))
        if handler.opt["mcp_tool"] == "list_releases"
    )
    destination_type = get_type_hints(release_handler.fn, include_extras=True)["destination"]
    destination_union = get_args(destination_type)[0]
    assert StudioReleaseDestination in get_args(destination_union)
    assert {destination.value for destination in StudioReleaseDestination} == {
        "soundcloud",
        "bandcamp",
        "youtube",
        "tiktok",
        "suno",
        "spotify",
        "apple_music",
        "other",
        "offline",
    }


def test_registry_only_keeps_get_account_when_studio_is_disabled() -> None:
    handlers = mcp_tool_handlers(_settings(studio_enabled=False))

    assert [handler.opt["mcp_tool"] for handler in handlers] == ["get_account"]


def _annotation_metadata(annotation: object) -> list[object]:
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        return [*_annotation_metadata(args[0]), *args[1:]]
    return [meta for arg in get_args(annotation) for meta in _annotation_metadata(arg)]


def test_argument_bounds_use_msgspec_meta_only() -> None:
    handlers = mcp_tool_handlers(_settings(studio_enabled=True))
    expected: dict[str, dict[str, dict[str, object]]] = {
        "list_artists": {
            "cursor": {"max_length": 4096},
            "limit": {"ge": 1, "le": 50},
        },
        "get_artist": {"artist_id": {"pattern": _UUID_PATTERN}},
        "list_artist_memories": {
            "artist_id": {"pattern": _UUID_PATTERN},
            "search_query": {"min_length": 1, "max_length": 100},
            "cursor": {"max_length": 4096},
            "limit": {"ge": 1, "le": 50},
        },
        "list_projects": {
            "artist_id": {"pattern": _UUID_PATTERN},
            "cursor": {"max_length": 4096},
            "limit": {"ge": 1, "le": 50},
        },
        "get_project": {"project_id": {"pattern": _UUID_PATTERN}},
        "list_tracks": {
            "project_id": {"pattern": _UUID_PATTERN},
            "artist_id": {"pattern": _UUID_PATTERN},
            "title_query": {"min_length": 1, "max_length": 100},
            "cursor": {"max_length": 4096},
            "limit": {"ge": 1, "le": 50},
        },
        "list_releases": {
            "track_id": {"pattern": _UUID_PATTERN},
            "project_id": {"pattern": _UUID_PATTERN},
            "artist_id": {"pattern": _UUID_PATTERN},
            "cursor": {"max_length": 4096},
            "limit": {"ge": 1, "le": 50},
        },
        "get_track": {
            "track_id": {"pattern": _UUID_PATTERN},
            "include": {"min_length": 1, "max_length": 7},
        },
        "search_studio": {
            "search_query": {"min_length": 2, "max_length": 100},
            "kinds": {"min_length": 1, "max_length": 5},
            "limit": {"ge": 1, "le": 20},
        },
    }
    bounds = ("ge", "le", "gt", "lt", "min_length", "max_length")

    for handler in handlers:
        tool_name = handler.opt["mcp_tool"]
        hints = get_type_hints(handler.fn, include_extras=True)
        for parameter_name, constraints in expected.get(tool_name, {}).items():
            metadata = _annotation_metadata(hints[parameter_name])
            assert any(
                isinstance(item, msgspec.Meta)
                and all(getattr(item, name) == value for name, value in constraints.items())
                for item in metadata
            ), f"{tool_name}.{parameter_name} must declare {constraints} with msgspec.Meta"
        for name, annotation in hints.items():
            for item in _annotation_metadata(annotation):
                if isinstance(item, ParameterKwarg):
                    assert not any(getattr(item, bound, None) is not None for bound in bounds), (
                        f"{tool_name}.{name} must not declare bounds in Parameter"
                    )


def test_track_sections_accept_seven_and_reject_empty_or_eight() -> None:
    seven = ["plan", "lyrics", "audio", "suno", "analysis", "releases", "release_kit"]
    assert msgspec.convert(seven, type=TrackSections) == seven

    for invalid in ([], [*seven, "plan"]):
        with pytest.raises(msgspec.ValidationError):
            msgspec.convert(invalid, type=TrackSections)
