"""The gate in front of ``/mcp``: a bearer token issued by our authorization server.

A refusal carries the ``WWW-Authenticate`` challenge that tells a client where to start the
OAuth flow (RFC 9728 §5.1), so it is answered even to a client that names a protocol
version we do not speak.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, cast
from uuid import UUID

import structlog
from litestar.exceptions import NotAuthorizedException, PermissionDeniedException

from src.api.mcp.principal import PRINCIPAL_STATE_KEY, McpPrincipal
from src.api.middleware.rate_limit import hit_rate_limit, parse_rate_limit
from src.api.security.mcp import (
    MCP_SCOPE_STUDIO_READ,
    MCP_VERIFIER_STATE_KEY,
    mcp_endpoints_for,
)
from src.api.services.mcp.errors import StudioUnavailable, ToolRateLimited

if TYPE_CHECKING:
    from litestar.connection import ASGIConnection
    from litestar.handlers import BaseRouteHandler

    from src.api.dependencies.mcp import McpTokenVerifier

logger = structlog.get_logger(__name__)

_OWNER_SCOPE_KEY: Final = "litestar_mcp.owner_id"


def _bearer_token(authorization: str) -> str | None:
    scheme, _, token = authorization.partition(" ")
    return (token.strip() or None) if scheme.lower() == "bearer" else None


async def mcp_bearer_guard(
    connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Admit a request that carries a live access token for this product's ``/mcp``.

    Args:
        connection: ASGI connection.
        _handler: Route handler (unused).

    Raises:
        NotFoundException: MCP is not served for this request.
        NotAuthorizedException: No token, or one that is not valid here.
        PermissionDeniedException: The token lacks the scope.
    """
    endpoints = mcp_endpoints_for(connection)
    challenge = f'Bearer resource_metadata="{endpoints.prm_url}", scope="{MCP_SCOPE_STUDIO_READ}"'
    token = _bearer_token(connection.headers.get("authorization", ""))
    if token is None:
        logger.info("mcp.auth.rejected", reason="no_bearer_token")
        raise NotAuthorizedException(headers={"WWW-Authenticate": challenge})
    verifier: McpTokenVerifier = connection.app.state[MCP_VERIFIER_STATE_KEY]
    context = await verifier.authenticate(
        token, tenant=endpoints.product_id, resource=endpoints.resource
    )
    if context is None:
        logger.info("mcp.auth.rejected", reason="invalid_token")
        raise NotAuthorizedException(
            headers={"WWW-Authenticate": f'{challenge}, error="invalid_token"'}
        )
    scopes = tuple(context.scope.split())
    if MCP_SCOPE_STUDIO_READ not in scopes:
        logger.info("mcp.auth.rejected", reason="insufficient_scope")
        raise PermissionDeniedException(
            headers={"WWW-Authenticate": f'{challenge}, error="insufficient_scope"'}
        )
    connection.state[PRINCIPAL_STATE_KEY] = McpPrincipal(
        user_id=UUID(context.subject),
        product_id=context.tenant,
        client_id=context.client_id,
        grant_id=UUID(context.grant_id),
        scopes=scopes,
    )
    cast("dict[str, Any]", connection.scope)[_OWNER_SCOPE_KEY] = context.subject


async def mcp_tool_rate_guard(
    connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Limit catalog calls by the connected OAuth grant, independent of platform egress IP."""
    principal: McpPrincipal | None = connection.state.get(PRINCIPAL_STATE_KEY)
    if principal is None:
        raise NotAuthorizedException()
    settings = connection.app.state["settings"]
    outcome = await hit_rate_limit(
        f"rate_limit:mcp_tool:{principal.grant_id}",
        parse_rate_limit(settings.rate_limit_mcp_tools),
    )
    if not outcome.allowed:
        raise ToolRateLimited(detail={"retry_after": outcome.retry_after or 0})


async def mcp_studio_guard(
    connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Refuse catalog tools when this request's product has no Studio feature."""
    product_config = connection.state.get("product_config")
    if product_config is None:
        raise RuntimeError("Product scope missing — ProductMiddleware not applied")
    if not product_config.has_feature("studio"):
        raise StudioUnavailable()
