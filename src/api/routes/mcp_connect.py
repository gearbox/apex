"""Consent and connected apps: what the signed-in user's browser calls.

Endpoints:
  GET    /v1/mcp/authorization-requests/{request_id}           — what a client is asking for
  POST   /v1/mcp/authorization-requests/{request_id}/decision  — approve or deny, once
  GET    /v1/mcp/connections                                   — the user's connected apps
  DELETE /v1/mcp/connections/{grant_id}                        — disconnect one

Served on the product's API host only, like ``/mcp`` itself (404 elsewhere).
Contract: ``docs/contracts/mcp-connect-contract.md``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID

from litestar import Controller, Request, delete, get, post
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.status_codes import HTTP_200_OK, HTTP_204_NO_CONTENT

from src.api.dependencies.auth import get_current_user_id
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.mcp import (
    McpAuthorizationRequestOut,
    McpConnectionOut,
    McpDecisionIn,
    McpDecisionOut,
)
from src.api.security import auth_guard
from src.api.security.mcp import mcp_endpoints_for, mcp_feature_guard
from src.api.services.mcp.consent import McpConsentService

if TYPE_CHECKING:
    from collections.abc import Sequence

_REQUEST_ERRORS = {
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description="mcp_request_not_found; not_found where MCP is not served.",
    ),
}
_CONNECTION_ERRORS = {
    404: ResponseSpec(
        data_container=ErrorEnvelope,
        description="mcp_connection_not_found; not_found where MCP is not served.",
    ),
}


class McpConnectController(Controller):
    """The consent page's and the Connected apps list's API."""

    path = "/v1/mcp"
    tags: Sequence[str] | None = ("MCP",)
    guards = [mcp_feature_guard, auth_guard]  # noqa: RUF012
    dependencies = {"current_user_id": Provide(get_current_user_id)}  # noqa: RUF012

    @get("/authorization-requests/{request_id:str}", responses=_REQUEST_ERRORS)
    async def get_authorization_request(
        self,
        product_id: str,
        request_id: str,
        mcp_consent_service: McpConsentService,
    ) -> McpAuthorizationRequestOut:
        """What a pending authorization request asks for."""
        return await mcp_consent_service.describe(request_id, product_id=product_id)

    @post(
        "/authorization-requests/{request_id:str}/decision",
        status_code=HTTP_200_OK,
        responses=_REQUEST_ERRORS,
    )
    async def decide_authorization_request(
        self,
        request: Request[Any, Any, Any],
        current_user_id: UUID,
        product_id: str,
        request_id: str,
        data: McpDecisionIn,
        mcp_consent_service: McpConsentService,
    ) -> McpDecisionOut:
        """Approve or deny. The answer says where to send the browser."""
        return await mcp_consent_service.decide(
            request_id,
            product_id=product_id,
            user_id=current_user_id,
            approve=data.decision == "approve",
            issuer=mcp_endpoints_for(request).issuer,
        )

    @get("/connections")
    async def list_connections(
        self,
        current_user_id: UUID,
        product_id: str,
        mcp_consent_service: McpConsentService,
    ) -> list[McpConnectionOut]:
        """The apps that currently have access, newest first."""
        return await mcp_consent_service.connections(user_id=current_user_id, product_id=product_id)

    @delete(
        "/connections/{grant_id:uuid}",
        status_code=HTTP_204_NO_CONTENT,
        responses=_CONNECTION_ERRORS,
    )
    async def disconnect(
        self,
        current_user_id: UUID,
        product_id: str,
        grant_id: UUID,
        mcp_consent_service: McpConsentService,
    ) -> None:
        """End one app's access."""
        await mcp_consent_service.disconnect(
            grant_id, user_id=current_user_id, product_id=product_id
        )
