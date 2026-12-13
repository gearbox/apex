"""Privacy-safe observability hooks for MCP tool calls."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog
from litestar_mcp.mcp.executor import MCPToolErrorResult

from src.api.mcp.principal import PRINCIPAL_STATE_KEY

if TYPE_CHECKING:
    from litestar import Request

    from src.api.mcp.principal import McpPrincipal

logger = structlog.get_logger(__name__)


def _field(value: object, name: str) -> object | None:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _result_count(result: object) -> int | None:
    """Read only the length of a page's public collection, never its values."""
    for field in ("items", "hits"):
        value = _field(result, field)
        if isinstance(value, (list, tuple)):
            return len(value)
    return None


def _error_code(exception: Exception | None) -> str | None:
    if exception is None:
        return None
    content: Any = exception.content if isinstance(exception, MCPToolErrorResult) else None
    code = _field(content, "error")
    return code if isinstance(code, str) else None


async def log_tool_call(
    tool_name: str,
    _arguments: dict[str, Any],
    request: Request[Any, Any, Any],
    *,
    result: object,
    exception: Exception | None,
    duration: float,
) -> None:
    """Emit one completion event containing identity and counts, never user content."""
    principal: McpPrincipal | None = request.state.get(PRINCIPAL_STATE_KEY)
    logger.info(
        "mcp.tool.completed",
        tool=tool_name,
        user_id=None if principal is None else str(principal.user_id),
        grant_id=None if principal is None else str(principal.grant_id),
        client_id=None if principal is None else principal.client_id,
        duration_ms=round(duration * 1000),
        outcome="error" if exception is not None else "ok",
        error=_error_code(exception),
        result_count=None if exception is not None else _result_count(result),
    )
