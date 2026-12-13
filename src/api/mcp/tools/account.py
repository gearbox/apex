"""``get_account``: who is signed in, and how much their studio holds."""

from __future__ import annotations

from src.api.mcp.principal import McpPrincipal  # noqa: TC001 - read by Litestar at runtime
from src.api.mcp.tools._tool import mcp_read_tool
from src.api.schemas.mcp import AccountSummary  # noqa: TC001 - read by Litestar at runtime
from src.api.services.mcp.catalog import (
    StudioCatalogService,  # noqa: TC001 - read by Litestar at runtime
)


@mcp_read_tool("get_account", studio=False, path="/_mcp/account")
async def get_account(
    mcp_principal: McpPrincipal, studio_catalog_service: StudioCatalogService
) -> AccountSummary:
    """Get the signed-in account's display name, product, and Studio item counts. Use this to identify the connected account before browsing its catalog."""
    return await studio_catalog_service.account_summary(mcp_principal)
