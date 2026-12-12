"""The OAuth 2.1 endpoints of the MCP server, and the two discovery documents.

Endpoints:
  GET  /.well-known/oauth-protected-resource/mcp  — protected resource metadata (RFC 9728)
  GET  /.well-known/oauth-authorization-server    — authorization server metadata (RFC 8414)
  POST /oauth/register                            — dynamic client registration (RFC 7591)
  GET  /oauth/authorize                           — starts consent: 302 to the frontend
  POST /oauth/token                               — authorization_code and refresh_token
  POST /oauth/revoke                              — token revocation (RFC 7009)

Refusals are answered in the OAuth shapes, never as the API's ``ErrorEnvelope``, so no
handler here raises for one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final
from urllib.parse import parse_qsl

import structlog
from litestar import Controller, MediaType, Request, Response, get, post
from litestar.status_codes import HTTP_200_OK, HTTP_201_CREATED, HTTP_302_FOUND
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.mcp import build_server_policy
from src.api.security.mcp import MCP_PATH, mcp_endpoints_for, mcp_feature_guard
from src.core.config import Settings
from src.db.repositories.mcp_oauth import McpOAuthRepository
from src.oauth_server import (
    AUTHORIZATION_PATH,
    AUTHORIZATION_SERVER_METADATA_PATH,
    PROTECTED_RESOURCE_METADATA_PREFIX,
    REGISTRATION_PATH,
    REVOCATION_PATH,
    TOKEN_PATH,
    AuthorizationServer,
    AuthorizeError,
    ErrorCode,
    OAuthError,
    RefreshReused,
    append_query,
    authorization_server_metadata,
    protected_resource_metadata,
    registration_response,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.api.security.mcp import McpEndpoints

logger = structlog.get_logger(__name__)

_NO_STORE: Final = {"Cache-Control": "no-store"}
_TOKEN_HEADERS: Final = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_FORM_CONTENT_TYPE: Final = "application/x-www-form-urlencoded"
_MAX_FORM_FIELDS: Final = 32
_MAX_BODY_BYTES: Final = 64 * 1024
"""Far more than any request here needs; anyone may call these endpoints."""
_LOGGED_ID_CHARS: Final = 8


def _json(
    body: Mapping[str, object],
    *,
    status_code: int = HTTP_200_OK,
    headers: dict[str, str] = _NO_STORE,
) -> Response[Any]:
    return Response(content=body, status_code=status_code, headers=dict(headers))


def _refused(error: OAuthError, *, headers: dict[str, str] = _NO_STORE) -> Response[Any]:
    return _json(error.body(), status_code=error.status, headers=headers)


def _redirect(location: str) -> Response[Any]:
    # The header is set as it is: a redirect URI must reach the browser unchanged.
    return Response(
        content=b"",
        status_code=HTTP_302_FOUND,
        media_type=MediaType.TEXT,
        headers={"Location": location, **_NO_STORE},
    )


async def _read_form(request: Request[Any, Any, Any]) -> dict[str, str]:
    """The parameters of a form-encoded body (RFC 6749 §3.2: none may be repeated).

    The body is not scanned by the app's U+0000 hook, so this refuses it itself.

    Raises:
        OAuthError: ``invalid_request``.
    """
    if request.content_type[0] != _FORM_CONTENT_TYPE:
        raise OAuthError(ErrorCode.INVALID_REQUEST, "The body must be form encoded.")
    try:
        pairs = parse_qsl((await request.body()).decode(), max_num_fields=_MAX_FORM_FIELDS)
    except ValueError:  # UnicodeDecodeError is one
        raise OAuthError(ErrorCode.INVALID_REQUEST, "The body is not form encoded.") from None
    form = dict(pairs)
    if len(form) != len(pairs):
        raise OAuthError(ErrorCode.INVALID_REQUEST, "A parameter is repeated.")
    if any("\x00" in name or "\x00" in value for name, value in pairs):
        raise OAuthError(ErrorCode.INVALID_REQUEST, "A parameter has a forbidden character.")
    return form


def _authorization_refused(
    endpoints: McpEndpoints, error: AuthorizeError, *, client_id: str
) -> Response[Any]:
    """To the client's redirect URI once that is validated, otherwise to the consent page."""
    logger.info(
        "mcp.oauth.authorize.rejected",
        error=error.error.value,
        client_id=client_id[:_LOGGED_ID_CHARS],
        redirected_to_client=error.redirect_uri is not None,
    )
    if error.redirect_uri is None:
        return _redirect(append_query(endpoints.consent_url_base, {"error": error.error.value}))
    answer = {"error": error.error.value}
    if error.state is not None:
        answer["state"] = error.state
    answer["iss"] = endpoints.issuer
    return _redirect(append_query(error.redirect_uri, answer))


class McpOAuthController(Controller):
    """The authorization server over HTTP. Answers 404 where MCP is not served."""

    path = "/"
    tags: Sequence[str] | None = ("MCP OAuth",)
    guards = [mcp_feature_guard]  # noqa: RUF012
    include_in_schema = False

    @get(f"{PROTECTED_RESOURCE_METADATA_PREFIX}{MCP_PATH}")
    async def protected_resource_document(
        self, request: Request[Any, Any, Any], settings: Settings
    ) -> Response[Any]:
        """Which authorization server protects ``/mcp``."""
        endpoints = mcp_endpoints_for(request)
        return _json(
            protected_resource_metadata(
                endpoints.resource, endpoints.issuer, build_server_policy(settings)
            )
        )

    @get(AUTHORIZATION_SERVER_METADATA_PATH)
    async def authorization_server_document(
        self, request: Request[Any, Any, Any], settings: Settings
    ) -> Response[Any]:
        """What the authorization server supports, and where."""
        endpoints = mcp_endpoints_for(request)
        return _json(authorization_server_metadata(endpoints.issuer, build_server_policy(settings)))

    @post(REGISTRATION_PATH, status_code=HTTP_201_CREATED, request_max_body_size=_MAX_BODY_BYTES)
    async def register_client(
        self,
        request: Request[Any, Any, Any],
        mcp_authorization_server: AuthorizationServer,
        session: AsyncSession,
        settings: Settings,
    ) -> Response[Any]:
        """Register a public client."""
        endpoints = mcp_endpoints_for(request)
        unused_clients = await McpOAuthRepository(session).count_unused_clients()
        if unused_clients >= settings.mcp_max_unused_clients:
            logger.warning("mcp.oauth.register.capacity", count=unused_clients)
            return _json(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "Registration is temporarily unavailable.",
                },
                status_code=503,
                headers={"Cache-Control": "no-store", "Retry-After": "3600"},
            )
        try:
            client = await mcp_authorization_server.register(
                await request.body(), tenant=endpoints.product_id
            )
        except OAuthError as exc:
            return _refused(exc)
        await session.commit()
        logger.info("mcp.oauth.registered", client_id=client.client_id[:_LOGGED_ID_CHARS])
        return _json(registration_response(client), status_code=HTTP_201_CREATED)

    @get(AUTHORIZATION_PATH)
    async def authorize(
        self,
        request: Request[Any, Any, Any],
        mcp_authorization_server: AuthorizationServer,
    ) -> Response[Any]:
        """Check an authorization request and send the browser to the consent page.

        Until the client and its redirect URI are both valid, a refusal goes to the consent
        page and never to the URI in the request.
        """
        endpoints = mcp_endpoints_for(request)
        pairs = list(request.query_params.multi_items())
        params = dict(pairs)
        client_id = params.get("client_id", "")
        if len(params) != len(pairs):
            repeated = AuthorizeError(ErrorCode.INVALID_REQUEST, "A parameter is repeated.")
            return _authorization_refused(endpoints, repeated, client_id=client_id)
        try:
            pending = await mcp_authorization_server.begin_authorization(
                params, tenant=endpoints.product_id, resource=endpoints.resource
            )
        except AuthorizeError as exc:
            return _authorization_refused(endpoints, exc, client_id=client_id)
        return _redirect(append_query(endpoints.consent_url_base, {"request": pending.request_id}))

    @post(TOKEN_PATH, status_code=HTTP_200_OK, request_max_body_size=_MAX_BODY_BYTES)
    async def issue_token(
        self,
        request: Request[Any, Any, Any],
        mcp_authorization_server: AuthorizationServer,
        session: AsyncSession,
    ) -> Response[Any]:
        """Exchange a code or a refresh token for tokens. Commits before it answers."""
        endpoints = mcp_endpoints_for(request)
        try:
            form = await _read_form(request)
        except OAuthError as exc:
            return _refused(exc, headers=_TOKEN_HEADERS)
        try:
            tokens = await mcp_authorization_server.exchange(
                form, tenant=endpoints.product_id, resource=endpoints.resource
            )
        except RefreshReused as exc:
            await session.commit()  # the revocation of the grant must persist
            logger.warning(
                "mcp.oauth.refresh.reused",
                grant_id=exc.grant_id,
                client_id=form.get("client_id", "")[:_LOGGED_ID_CHARS],
            )
            return _refused(exc, headers=_TOKEN_HEADERS)
        except OAuthError as exc:
            await session.rollback()
            return _refused(exc, headers=_TOKEN_HEADERS)
        await session.commit()
        logger.info(
            "mcp.oauth.token.issued",
            grant_type=form["grant_type"],
            grant_id=tokens.grant_id,
            client_id=tokens.client_id[:_LOGGED_ID_CHARS],
        )
        return _json(tokens.body(), headers=_TOKEN_HEADERS)

    @post(REVOCATION_PATH, status_code=HTTP_200_OK, request_max_body_size=_MAX_BODY_BYTES)
    async def revoke_token(
        self,
        request: Request[Any, Any, Any],
        mcp_authorization_server: AuthorizationServer,
        session: AsyncSession,
    ) -> Response[Any]:
        """Revoke the grant behind a token. Never says whether the token existed."""
        endpoints = mcp_endpoints_for(request)
        try:
            form = await _read_form(request)
            await mcp_authorization_server.revoke(form, tenant=endpoints.product_id)
        except OAuthError as exc:
            await session.rollback()
            return _refused(exc)
        await session.commit()
        return Response(
            content=b"",
            status_code=HTTP_200_OK,
            media_type=MediaType.TEXT,
            headers=dict(_NO_STORE),
        )
