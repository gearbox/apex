"""Client-facing errors of the consent and connections API (one handler in ``app.py``)."""

from __future__ import annotations

from typing import ClassVar

__all__ = [
    "BadToolRequest",
    "InvalidToolCursor",
    "McpConnectError",
    "McpConnectionNotFound",
    "McpRequestNotFound",
    "McpToolError",
    "StudioUnavailable",
    "ToolRateLimited",
]


class McpConnectError(Exception):
    """Base: a stable code, a status and a static message."""

    code: ClassVar[str] = "mcp_error"
    status_code: ClassVar[int] = 400
    message: ClassVar[str] = "The request failed."

    def __init__(self) -> None:
        super().__init__(self.code)


class McpRequestNotFound(McpConnectError):
    """The authorization request is unknown, expired, already decided or another product's."""

    code = "mcp_request_not_found"
    status_code = 404
    message = "This authorization request has expired or was already answered."


class McpConnectionNotFound(McpConnectError):
    """The connected app is unknown, already disconnected or someone else's."""

    code = "mcp_connection_not_found"
    status_code = 404
    message = "Connected app not found."


class McpToolError(Exception):
    """A safe, stable error returned by an MCP catalog tool."""

    code = "mcp_tool_error"
    status_code = 400
    message = "The tool request could not be completed."

    def __init__(self, *, detail: dict[str, object] | None = None) -> None:
        super().__init__(self.code)
        self.detail = detail


class BadToolRequest(McpToolError):
    """A well-formed tool call whose semantic argument is outside the contract."""

    code = "bad_request"
    status_code = 400
    message = "The tool arguments are invalid."


class InvalidToolCursor(McpToolError):
    """A cursor is malformed or bound to another tool or filter set."""

    code = "invalid_cursor"
    status_code = 400
    message = "The page cursor is invalid for this request."


class StudioUnavailable(McpToolError):
    """The current product does not provide Studio catalog tools."""

    code = "studio_unavailable"
    status_code = 404
    message = "Studio is not available for this product."


class ToolRateLimited(McpToolError):
    """The connected grant exceeded its MCP tool-call budget."""

    code = "too_many_requests"
    status_code = 429
    message = "Too many tool calls. Try again shortly."
