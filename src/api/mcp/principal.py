"""Who an MCP request acts for."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from uuid import UUID  # noqa: TC003 - read by Litestar at runtime

PRINCIPAL_STATE_KEY: Final = "mcp_principal"
"""Request state key the bearer guard writes and the tools' dependency reads."""


@dataclass(frozen=True, slots=True, kw_only=True)
class McpPrincipal:
    """The authenticated user and client behind an MCP request."""

    user_id: UUID
    product_id: str
    client_id: str
    grant_id: UUID
    scopes: tuple[str, ...]
