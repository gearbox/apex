"""MCP catalog cursors are versioned and bound to their tool and filters."""

from __future__ import annotations

import base64

import msgspec
import pytest

from src.api.services.mcp.cursors import CursorPayload, decode, encode
from src.api.services.mcp.errors import InvalidToolCursor


def test_cursors_decode_with_canonical_filter_order() -> None:
    first = {"artist_id": "artist", "query": "rain"}
    reordered = {"query": "rain", "artist_id": "artist"}

    cursor = encode(
        "list_artist_memories", first, ["2026-01-01", "2026-01-02T00:00:00+00:00", "id"]
    )

    assert decode("list_artist_memories", reordered, cursor) == [
        "2026-01-01",
        "2026-01-02T00:00:00+00:00",
        "id",
    ]


@pytest.mark.parametrize(
    ("tool", "filters", "cursor"),
    [
        ("list_artists", {}, "garbage!"),
        ("list_projects", {}, encode("list_artists", {}, ["stamp", "id"])),
        ("list_tracks", {"artist_id": "different"}, encode("list_tracks", {}, ["stamp", "id"])),
    ],
)
def test_a_cursor_from_another_request_is_invalid(
    tool: str, filters: dict[str, object], cursor: str
) -> None:
    with pytest.raises(InvalidToolCursor):
        decode(tool, filters, cursor)


def test_a_wrong_cursor_version_is_invalid() -> None:
    payload = CursorPayload(v=2, tool="list_artists", f="0" * 16, k=["stamp", "id"])
    cursor = base64.urlsafe_b64encode(msgspec.json.encode(payload)).decode().rstrip("=")

    with pytest.raises(InvalidToolCursor):
        decode("list_artists", {}, cursor)


def test_a_cursor_with_malformed_keys_is_invalid() -> None:
    cursor = encode("list_artists", {}, ["not-a-date"])

    with pytest.raises(InvalidToolCursor):
        decode("list_artists", {}, cursor)
