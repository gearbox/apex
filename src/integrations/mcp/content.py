"""Helpers for generic MCP content blocks."""

from __future__ import annotations

from typing import TYPE_CHECKING

import msgspec
from msgspec import Struct

from src.integrations.mcp.errors import McpProtocolError

if TYPE_CHECKING:
    from src.integrations.mcp.wire import ToolResult

__all__ = ["first_text_block"]


class _ContentBlock(Struct, frozen=True, kw_only=True):
    type: str
    text: str | None = None


def first_text_block(result: ToolResult) -> str | None:
    """Return the first text block without decoding or inspecting later blocks."""
    for raw in result.content:
        try:
            block = msgspec.json.decode(bytes(raw), type=_ContentBlock, strict=True)
        except (msgspec.DecodeError, TypeError, ValueError):
            raise McpProtocolError("malformed_message") from None
        if block.type == "text":
            if block.text is None:
                raise McpProtocolError("malformed_message")
            return block.text
    return None
