"""Opaque, filter-bound base64url cursors for MCP catalog pages."""

from __future__ import annotations

import base64
import hashlib
import re
from typing import TYPE_CHECKING

import msgspec

from src.api.services.mcp.errors import InvalidToolCursor

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_TOKEN = re.compile(r"^[A-Za-z0-9_-]+$")
_KEY_LENGTHS = {
    "list_artists": 2,
    "list_artist_memories": 3,
    "list_projects": 2,
    "list_tracks": 2,
    "list_releases": 3,
}


class CursorPayload(msgspec.Struct, frozen=True, kw_only=True, forbid_unknown_fields=True):
    """Versioned cursor payload; all keyset values use stable string forms."""

    v: int
    tool: str
    f: str
    k: list[str]


def _filter_fingerprint(filters: Mapping[str, object]) -> str:
    canonical = {key: filters[key] for key in sorted(filters) if filters[key] is not None}
    encoded = msgspec.json.encode(canonical)
    return hashlib.sha256(encoded).hexdigest()[:16]


def encode(tool: str, filters: Mapping[str, object], keys: Sequence[str]) -> str:
    """Encode the last row's keyset values, bound to the tool and normalized filters."""
    payload = CursorPayload(v=1, tool=tool, f=_filter_fingerprint(filters), k=list(keys))
    return base64.urlsafe_b64encode(msgspec.json.encode(payload)).decode("ascii").rstrip("=")


def decode(tool: str, filters: Mapping[str, object], cursor: str) -> list[str]:
    """Decode and validate a cursor, raising ``InvalidToolCursor`` for any mismatch."""
    if not cursor or _TOKEN.fullmatch(cursor) is None:
        raise InvalidToolCursor()
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = msgspec.json.decode(raw, type=CursorPayload, strict=True)
    except (ValueError, TypeError, msgspec.DecodeError) as exc:
        raise InvalidToolCursor() from exc
    if (
        payload.v != 1
        or payload.tool != tool
        or payload.f != _filter_fingerprint(filters)
        or len(payload.k) != _KEY_LENGTHS.get(tool)
        or any(not isinstance(key, str) for key in payload.k)
    ):
        raise InvalidToolCursor()
    return payload.k
