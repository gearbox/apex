"""Shared declaration for internal, read-only MCP tool routes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from litestar import get
from litestar_mcp.mcp.executor import require_internal_dispatch

from src.api.mcp.guard import mcp_studio_guard, mcp_tool_rate_guard
from src.api.services.mcp.errors import BadToolRequest

if TYPE_CHECKING:
    from collections.abc import Callable

    from litestar.handlers import HTTPRouteHandler


def uuid_argument(value: str, name: str) -> UUID:
    """Parse a UUID string inside the handler so MCP errors use Apex's standard envelope."""
    try:
        return UUID(value)
    except (TypeError, ValueError) as exc:
        raise BadToolRequest(detail={"parameter": name}) from exc


def mcp_read_tool(
    name: str, *, studio: bool = True, path: str | None = None
) -> Callable[[Callable[..., Any]], HTTPRouteHandler]:
    """Decorate a GET handler as an internal, read-only MCP tool route."""
    guards = [require_internal_dispatch, mcp_tool_rate_guard]
    if studio:
        guards.append(mcp_studio_guard)
    return get(
        path or f"/_mcp/{name}",
        mcp_tool=name,
        mcp_read_only=True,
        guards=guards,
        include_in_schema=False,
    )
