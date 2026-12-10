"""Safe errors raised by the generic MCP transport.

Exception strings contain only fixed reasons or HTTP status codes. Response bodies and selected
headers stay available to the integration that owns the server-specific machine fields.
"""

from __future__ import annotations

from typing import Final

__all__ = ["McpError", "McpHttpError", "McpProtocolError", "McpTransportError"]

_PROTOCOL_REASONS: Final = frozenset(
    {
        "unsupported_protocol_version",
        "no_response",
        "malformed_message",
        "body_too_large",
        "jsonrpc_error",
        "unexpected_content_type",
    }
)


class McpError(Exception):
    """Base. Its string never contains a URL, token, argument or server message."""


class McpHttpError(McpError):
    """A non-success HTTP response, with a bounded body for machine-field parsing."""

    def __init__(
        self,
        status: int,
        *,
        www_authenticate: str | None,
        retry_after: str | None,
        body: bytes,
    ) -> None:
        self.status = status
        self.www_authenticate = www_authenticate
        self.retry_after = retry_after
        self.body = body
        super().__init__(f"http_{status}")


class McpProtocolError(McpError):
    """A fixed-prose protocol failure; a JSON-RPC error may retain its numeric code."""

    def __init__(self, reason: str, *, code: int | None = None) -> None:
        self.reason = reason if reason in _PROTOCOL_REASONS else "malformed_message"
        self.code = code
        super().__init__(self.reason)


class McpTransportError(McpError):
    """A network or request construction failure without the underlying sensitive details."""

    def __init__(self) -> None:
        super().__init__("transport_error")
