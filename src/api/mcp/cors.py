"""Opt-in CORS for the browser-facing MCP and OAuth endpoints.

Litestar's CORS middleware answers preflights before application middleware runs. This
wrapper is installed around ``Litestar.asgi_handler`` so explicitly configured MCP origins
can be handled without broadening the product API's CORS policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from litestar.datastructures.headers import MutableScopeHeaders
from litestar.enums import ScopeType

from src.api.cors import build_cors_config
from src.api.security.mcp import MCP_PATH
from src.oauth_server import (
    AUTHORIZATION_SERVER_METADATA_PATH,
    PROTECTED_RESOURCE_METADATA_PREFIX,
    REGISTRATION_PATH,
    REVOCATION_PATH,
    TOKEN_PATH,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from litestar.types import ASGIApp, Message, Receive, Scope, Send

    from src.api.security.mcp import McpEndpoints
    from src.core.config import Settings

MCP_CORS_ALLOWED_HEADERS: Final = frozenset(
    {"authorization", "content-type", "mcp-protocol-version", "mcp-session-id", "last-event-id"}
)
MCP_CORS_EXPOSED_HEADERS: Final = (
    "WWW-Authenticate",
    "Mcp-Session-Id",
    "MCP-Protocol-Version",
)
MCP_CORS_MAX_AGE_SECONDS: Final = 600

_MCP_CORS_METHODS: Final = {
    MCP_PATH: frozenset({"POST"}),
    f"{PROTECTED_RESOURCE_METADATA_PREFIX}{MCP_PATH}": frozenset({"GET"}),
    AUTHORIZATION_SERVER_METADATA_PATH: frozenset({"GET"}),
    REGISTRATION_PATH: frozenset({"POST"}),
    TOKEN_PATH: frozenset({"POST"}),
    REVOCATION_PATH: frozenset({"POST"}),
}
_DEFAULT_PORTS: Final = {"http": 80, "https": 443}


def normalize_origin(value: str) -> str | None:
    """Return a normalized bare HTTP(S) origin, or ``None`` for anything else."""
    if not value or value != value.strip() or "*" in value:
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in _DEFAULT_PORTS
        or not parsed.netloc
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
        or parsed.netloc.endswith(":")
        or any(char.isspace() for char in parsed.netloc)
    ):
        return None
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if ":" in host:  # retain the brackets required around an IPv6 authority
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def normalize_allowed_origins(origins: list[str], *, debug: bool) -> list[str]:
    """Validate, normalize and deduplicate the configured MCP browser origins."""
    normalized: list[str] = []
    seen: set[str] = set()
    product_cors = build_cors_config(debug=debug)
    for origin in origins:
        canonical = normalize_origin(origin)
        if canonical is None:
            raise ValueError(
                "MCP_ALLOWED_ORIGINS entries must be bare https origins (or localhost/127.0.0.1 http origins with DEBUG)"
            )
        parsed = urlsplit(canonical)
        if parsed.scheme == "http" and not (
            debug and parsed.hostname in {"localhost", "127.0.0.1"}
        ):
            raise ValueError(
                "MCP_ALLOWED_ORIGINS http origins are limited to localhost and 127.0.0.1 with DEBUG"
            )
        if product_cors.is_origin_allowed(canonical):
            raise ValueError(
                "MCP_ALLOWED_ORIGINS must not include an origin already allowed by product CORS"
            )
        if canonical not in seen:
            normalized.append(canonical)
            seen.add(canonical)
    return normalized


@dataclass(frozen=True, slots=True, kw_only=True)
class McpCorsPolicy:
    """The browser CORS surface for the served MCP OAuth endpoints."""

    origins: frozenset[str]
    hosts: Mapping[str, McpEndpoints]
    methods_by_path: Mapping[str, frozenset[str]]

    def applies(self, *, path: str, origin: str | None, host: str) -> bool:
        """Whether this exact configured origin may call this path on this API host."""
        canonical = None if origin is None else normalize_origin(origin)
        endpoint = next((served for served in self.hosts.values() if served.serves(host)), None)
        return (
            path in self.methods_by_path
            and canonical in self.origins
            and endpoint is not None
            and endpoint.serves(host)
        )


def build_mcp_cors_policy(
    settings: Settings, endpoints: Mapping[str, McpEndpoints]
) -> McpCorsPolicy | None:
    """Build the policy; ``None`` when MCP is off or no browser origin is configured."""
    if not endpoints or not settings.mcp_allowed_origins:
        return None
    hosts = {endpoint.authority: endpoint for endpoint in endpoints.values()}
    if not hosts:
        return None
    return McpCorsPolicy(
        origins=frozenset(settings.mcp_allowed_origins),
        hosts=hosts,
        methods_by_path=_MCP_CORS_METHODS,
    )


def _append_vary_origin(headers: MutableScopeHeaders) -> None:
    values = headers.getall("Vary", [])
    vary = [part.strip() for value in values for part in value.split(",") if part.strip()]
    if "*" not in vary and not any(part.lower() == "origin" for part in vary):
        vary.append("Origin")
    if vary:
        headers["Vary"] = ", ".join(vary)


class McpCorsMiddleware:
    """Pure ASGI CORS wrapper for the configured MCP paths and origins."""

    def __init__(self, app: ASGIApp, policy: McpCorsPolicy) -> None:
        self.app = app
        self.policy = policy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != ScopeType.HTTP:
            await self.app(scope, receive, send)
            return

        request_headers = MutableScopeHeaders(scope)
        origin = request_headers.get("Origin")
        host = request_headers.get("Host", "")
        path = scope.get("path", "")
        if not self.policy.applies(path=path, origin=origin, host=host):
            await self.app(scope, receive, send)
            return

        response_origin = origin or ""
        if (
            str(scope.get("method", "")).upper() == "OPTIONS"
            and request_headers.get("Access-Control-Request-Method") is not None
        ):
            method = request_headers["Access-Control-Request-Method"].strip().upper()
            requested_headers = [
                value.strip()
                for value in request_headers.get("Access-Control-Request-Headers", "").split(",")
                if value.strip()
            ]
            allowed_methods = self.policy.methods_by_path[path]
            headers_allowed = all(
                header.lower() in MCP_CORS_ALLOWED_HEADERS for header in requested_headers
            )
            if method not in allowed_methods or not headers_allowed:
                body = b"Disallowed CORS method or headers"
                await send(
                    {
                        "type": "http.response.start",
                        "status": 400,
                        "headers": [
                            (b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body, "more_body": False})
                return

            response_headers = [
                (b"access-control-allow-origin", response_origin.encode("latin-1")),
                (b"vary", b"Origin"),
                (
                    b"access-control-allow-methods",
                    ", ".join(sorted(allowed_methods)).encode("ascii"),
                ),
                (
                    b"access-control-max-age",
                    str(MCP_CORS_MAX_AGE_SECONDS).encode("ascii"),
                ),
            ]
            if requested_headers:
                response_headers.append(
                    (
                        b"access-control-allow-headers",
                        ", ".join(requested_headers).encode("latin-1"),
                    )
                )
            await send(
                {
                    "type": "http.response.start",
                    "status": 204,
                    "headers": response_headers,
                }
            )
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableScopeHeaders.from_message(message)
                headers["Access-Control-Allow-Origin"] = response_origin
                headers.pop("Access-Control-" + "Allow-" + "Credentials", None)
                _append_vary_origin(headers)
                headers["Access-Control-Expose-Headers"] = ", ".join(MCP_CORS_EXPOSED_HEADERS)
            await send(message)

        await self.app(scope, receive, send_with_cors)
