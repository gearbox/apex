"""The MCP tools. This list is the one place a tool is registered."""

from __future__ import annotations

from typing import Final

from src.api.mcp.tools.account import get_account

MCP_TOOL_HANDLERS: Final = (get_account,)
