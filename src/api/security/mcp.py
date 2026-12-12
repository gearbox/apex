"""Where MCP is served, and the gate in front of it (D2″).

MCP and its OAuth server are invisible, not forbidden, when they are off: a product without
them, or a request to any host but the product's configured API host, gets 404.

Every MCP and OAuth URL is built here, once, from settings. Nothing about an issuer, a
resource or a redirect ever comes from a request header.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

from litestar.exceptions import NotFoundException

from src.core.product import MCP_FEATURE
from src.core.product_registry import PRODUCT_REGISTRY
from src.oauth_server import AUTHORIZATION_SERVER_METADATA_PATH, PROTECTED_RESOURCE_METADATA_PREFIX

if TYPE_CHECKING:
    from collections.abc import Mapping

    from litestar.connection import ASGIConnection
    from litestar.handlers import BaseRouteHandler

    from src.core.config import Settings
    from src.core.product import ProductConfig

MCP_PATH: Final = "/mcp"
MCP_SCOPE_STUDIO_READ: Final = "studio:read"
"""The one scope there is: read the signed-in account and its studio."""
MCP_RESOURCE_NAME: Final = "Synthara"
MCP_VERIFIER_STATE_KEY: Final = "mcp_token_verifier"
"""``app.state`` key of the object the bearer guard verifies access tokens with."""
MCP_ENDPOINTS_STATE_KEY: Final = "mcp_endpoints"
"""``app.state`` key of the served products' :class:`McpEndpoints`, by product id."""

_DEFAULT_PORTS: Final = {"https": ":443", "http": ":80"}
_SURFACE_PREFIXES: Final = (
    MCP_PATH,
    "/oauth",
    "/v1/mcp",
    PROTECTED_RESOURCE_METADATA_PREFIX,
    AUTHORIZATION_SERVER_METADATA_PATH,
)


def is_mcp_surface_path(path: str) -> bool:
    """Whether a path belongs to MCP or its authorization server.

    These answer 404 to any host that is not a served API host, so ``ProductMiddleware``
    answers them the same way when it cannot tell the product at all.
    """
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in _SURFACE_PREFIXES)


@dataclass(frozen=True, slots=True, kw_only=True)
class McpEndpoints:
    """The URLs of one product's MCP server and authorization server.

    Attributes:
        product_id: The product served.
        issuer: The OAuth issuer: the product's public API origin.
        resource: The MCP endpoint, which access tokens are issued for.
        prm_url: The protected resource metadata document of ``resource``.
        consent_url_base: The frontend page that asks the user to approve a client.
    """

    product_id: str
    issuer: str
    resource: str
    prm_url: str
    consent_url_base: str

    @property
    def authority(self) -> str:
        """The ``host[:port]`` requests must be addressed to."""
        return urlsplit(self.issuer).netloc.lower()

    def serves(self, host_header: str) -> bool:
        """Whether a ``Host`` header names this API (a default port may be spelled out)."""
        default_port = _DEFAULT_PORTS[urlsplit(self.issuer).scheme]
        return host_header.lower().removesuffix(default_port) == self.authority.removesuffix(
            default_port
        )


def build_mcp_endpoints(settings: Settings) -> dict[str, McpEndpoints]:
    """The endpoints of every product MCP is served for; empty when MCP is off.

    Args:
        settings: Validated settings (``validate_mcp_config`` guarantees the URLs).
    """
    if not settings.mcp_enabled:
        return {}
    endpoints: dict[str, McpEndpoints] = {}
    for product in PRODUCT_REGISTRY.values():
        issuer = settings.api_public_url_for(product.slug)
        if not product.has_feature(MCP_FEATURE) or not issuer:
            continue
        endpoints[product.slug] = McpEndpoints(
            product_id=product.slug,
            issuer=issuer,
            resource=f"{issuer}{MCP_PATH}",
            prm_url=f"{issuer}{PROTECTED_RESOURCE_METADATA_PREFIX}{MCP_PATH}",
            consent_url_base=(
                f"{settings.app_url_for(product.slug).rstrip('/')}"
                f"{settings.mcp_consent_frontend_path}"
            ),
        )
    return endpoints


def mcp_endpoints_for(connection: ASGIConnection[Any, Any, Any, Any]) -> McpEndpoints:
    """The endpoints this request is addressed to.

    Args:
        connection: ASGI connection (``product_config`` is set by ``ProductMiddleware``).

    Returns:
        The request product's endpoints.

    Raises:
        NotFoundException: MCP is off, the product has none, or the request's ``Host`` is
            not the product's API host.
        RuntimeError: ``ProductMiddleware`` did not run (a wiring bug, not a client error).
    """
    product_config: ProductConfig | None = connection.state.get("product_config")
    if product_config is None:
        raise RuntimeError("Product scope missing — ProductMiddleware not applied")
    served: Mapping[str, McpEndpoints] = connection.app.state.get(MCP_ENDPOINTS_STATE_KEY) or {}
    endpoints = served.get(product_config.slug)
    if endpoints is None or not endpoints.serves(connection.headers.get("host", "")):
        raise NotFoundException()
    return endpoints


async def mcp_feature_guard(
    connection: ASGIConnection[Any, Any, Any, Any], _handler: BaseRouteHandler
) -> None:
    """Raise 404 unless MCP is served for this request (runs before ``auth_guard``).

    Args:
        connection: ASGI connection.
        _handler: Route handler (unused).

    Raises:
        NotFoundException: See :func:`mcp_endpoints_for`.
    """
    mcp_endpoints_for(connection)
