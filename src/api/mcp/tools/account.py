"""``get_account``: who is signed in, and how much their studio holds."""

from __future__ import annotations

from litestar import get
from litestar_mcp.mcp.executor import require_internal_dispatch

from src.api.mcp.principal import McpPrincipal
from src.api.schemas.mcp import AccountSummary
from src.api.services.mcp.catalog import (
    StudioCatalogService,
)


@get(
    "/_mcp/account",
    mcp_tool="get_account",
    mcp_read_only=True,
    guards=[require_internal_dispatch],
    include_in_schema=False,
)
async def get_account(
    mcp_principal: McpPrincipal, studio_catalog_service: StudioCatalogService
) -> AccountSummary:
    """Get the signed-in Synthara account: display name, product and studio item counts."""
    return await studio_catalog_service.account_summary(mcp_principal)
