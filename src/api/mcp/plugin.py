"""The ``litestar-mcp`` plugin behind ``/mcp``."""

from __future__ import annotations

from typing import TYPE_CHECKING

from litestar_mcp import LitestarMCP, MCPConfig

from src.api.mcp.guard import mcp_bearer_guard
from src.api.mcp.hooks import log_tool_call
from src.api.security.mcp import MCP_PATH, MCP_RESOURCE_NAME

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.api.security.mcp import McpEndpoints
    from src.core.config import Settings


def build_mcp_plugin(
    settings: Settings, endpoints: Mapping[str, McpEndpoints]
) -> LitestarMCP | None:
    """The plugin serving ``/mcp``, or ``None`` when no product is served.

    No store is configured: nothing about an MCP session is kept.

    Args:
        settings: The origins a browser-based client may call from.
        endpoints: The served products' URLs; their hosts are the only ones accepted.
    """
    if not endpoints:
        return None
    return LitestarMCP(
        MCPConfig(
            base_path=MCP_PATH,
            guards=[mcp_bearer_guard],
            allowed_origins=list(settings.mcp_allowed_origins),
            allowed_hosts=sorted(served.authority for served in endpoints.values()),
            enable_get_sse=False,
            include_in_schema=False,
            auto_output_schema=True,
            name=MCP_RESOURCE_NAME,
            after_tool_call=log_tool_call,
        )
    )
