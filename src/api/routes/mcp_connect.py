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

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from litestar import Controller, Request, delete, get, post
from litestar.di import Provide
from litestar.openapi.datastructures import ResponseSpec
from litestar.status_codes import HTTP_200_OK, HTTP_204_NO_CONTENT
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.dependencies.auth import get_current_token_payload, get_current_user_id
from src.api.schemas.errors import ErrorEnvelope
from src.api.schemas.mcp import (
    McpAuthorizationRequestOut,
    McpConnectionOut,
    McpDecisionIn,
    McpDecisionOut,
)
from src.api.security import auth_guard, recheck_revocation_or_raise
from src.api.security.jwt import TokenPayload
from src.api.security.mcp import mcp_endpoints_for, mcp_feature_guard
from src.api.services.mcp.consent import McpConsentService
from src.api.services.token_revocation import TokenRevocationService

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
    dependencies = {  # noqa: RUF012
        "current_user_id": Provide(get_current_user_id),
        "token_payload": Provide(get_current_token_payload),
    }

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
        session: AsyncSession,
        token_payload: TokenPayload,
        token_revocation_service: TokenRevocationService,
    ) -> McpDecisionOut:
        """Approve or deny. The answer says where to send the browser."""
        approve = data.decision == "approve"
        if approve:
            # Keep this user-row lock through the route's transaction commit. The code is
            # written only after the recheck, and its timestamp remains bound to this token.
            await recheck_revocation_or_raise(
                session=session,
                actor_id=current_user_id,
                token_payload=token_payload,
                token_revocation_service=token_revocation_service,
            )
        return await mcp_consent_service.decide(
            request_id,
            product_id=product_id,
            user_id=current_user_id,
            approve=approve,
            issuer=mcp_endpoints_for(request).issuer,
            session_issued_at=datetime.fromtimestamp(token_payload.iat, UTC),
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
