"""Client-facing errors of the consent and connections API (one handler in ``app.py``)."""

from __future__ import annotations

from typing import ClassVar

__all__ = ["McpConnectError", "McpConnectionNotFound", "McpRequestNotFound"]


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
