"""Strict JSON-RPC structures used by the generic MCP client."""

from __future__ import annotations

from typing import Literal

import msgspec
from msgspec import Struct

__all__ = ["InitializeResult", "JsonRpcError", "JsonRpcResponse", "ToolResult"]


class JsonRpcError(Struct, frozen=True, kw_only=True):
    code: int
    message: str


class JsonRpcResponse(Struct, frozen=True, kw_only=True):
    jsonrpc: Literal["2.0"]
    id: int | str | None = None
    result: msgspec.Raw | None = None
    error: JsonRpcError | None = None


class _JsonRpcResponseObject(Struct, frozen=True, kw_only=True):
    """Temporary decoded form; msgspec Raw is attached from the original JSON value afterward."""

    jsonrpc: Literal["2.0"]
    id: int | str | None = None
    result: object | None = None
    error: JsonRpcError | None = None


class InitializeResult(Struct, frozen=True, kw_only=True):
    protocolVersion: str


class ToolResult(Struct, frozen=True, kw_only=True):
    content: list[msgspec.Raw] = msgspec.field(default_factory=list)
    structuredContent: dict[str, object] | None = None
    isError: bool = False
