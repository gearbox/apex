"""What the signed-in user sees and decides about MCP clients. Never commits."""

from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import structlog

from src.api.schemas.mcp import (
    McpAuthorizationRequestOut,
    McpClientOut,
    McpConnectionOut,
    McpDecisionOut,
    McpRedirectOut,
)
from src.api.services.mcp.errors import McpConnectionNotFound, McpRequestNotFound
from src.api.services.mcp.known_clients import verified_name
from src.core.enums import McpGrantRevokedReason
from src.oauth_server import RedirectKind, validate_redirect_uri

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from src.db.repositories.mcp_oauth import McpOAuthRepository
    from src.oauth_server import AuthorizationServer, Clock, RegisteredClient

logger = structlog.get_logger(__name__)


def _client_out(client: RegisteredClient, redirect_uri: str) -> McpClientOut:
    kind = validate_redirect_uri(redirect_uri)
    parts = urlsplit(redirect_uri)
    known = verified_name(client.redirect_uris)
    return McpClientOut(
        name=client.client_name,
        verified=known is not None,
        verified_name=known,
        redirect=McpRedirectOut(
            kind=kind.value,
            host=parts.scheme if kind is RedirectKind.APP else (parts.hostname or ""),
        ),
    )


class McpConsentService:
    """Describe and decide authorization requests; list and end connections."""

    def __init__(
        self,
        *,
        server: AuthorizationServer,
        repository: McpOAuthRepository,
        clock: Clock,
    ) -> None:
        """Wire the service.

        Args:
            server: The authorization server of this request.
            repository: Bound to the request's session.
            clock: The current time.
        """
        self._server = server
        self._repository = repository
        self._clock = clock

    async def describe(self, request_id: str, *, product_id: str) -> McpAuthorizationRequestOut:
        """What a pending request asks for.

        Raises:
            McpRequestNotFound: Unknown, expired, decided or another product's.
        """
        pending = await self._server.describe(request_id, tenant=product_id)
        client = (
            None
            if pending is None
            else await self._repository.get_client(pending.client_id, tenant=product_id)
        )
        if pending is None or client is None:
            raise McpRequestNotFound
        return McpAuthorizationRequestOut(
            request_id=pending.request_id,
            client=_client_out(client, pending.redirect_uri),
            scopes=pending.scope.split(),
            expires_at=pending.expires_at,
        )

    async def decide(
        self,
        request_id: str,
        *,
        product_id: str,
        user_id: UUID,
        approve: bool,
        issuer: str,
        session_issued_at: datetime,
    ) -> McpDecisionOut:
        """Approve or deny a pending request, once.

        Raises:
            McpRequestNotFound: Unknown, expired, already decided or another product's.
        """
        redirect_to = await self._server.decide(
            request_id,
            tenant=product_id,
            subject=str(user_id),
            approve=approve,
            issuer=issuer,
            session_issued_at=session_issued_at,
        )
        if redirect_to is None:
            raise McpRequestNotFound
        logger.info("mcp.oauth.consent.decided", approved=approve, user_id=str(user_id))
        return McpDecisionOut(redirect_to=redirect_to)

    async def connections(self, *, user_id: UUID, product_id: str) -> list[McpConnectionOut]:
        """The user's connected apps, newest first."""
        grants = await self._repository.list_active_grants(
            user_id, product_id, now=self._clock.now()
        )
        return [
            McpConnectionOut(
                grant_id=grant.id,
                client=_client_out(client, client.redirect_uris[0]),
                scopes=grant.scope.split(),
                connected_at=grant.created_at,
                last_used_at=grant.last_refreshed_at or grant.created_at,
            )
            for grant, client in grants
        ]

    async def disconnect(self, grant_id: UUID, *, user_id: UUID, product_id: str) -> None:
        """End one connected app's access.

        Raises:
            McpConnectionNotFound: Unknown, already revoked or not this user's.
        """
        revoked = await self._repository.revoke_user_grant(
            grant_id,
            user_id=user_id,
            product_id=product_id,
            reason=McpGrantRevokedReason.USER_DISCONNECTED,
            now=self._clock.now(),
        )
        if not revoked:
            raise McpConnectionNotFound
        logger.info("mcp.oauth.disconnected", user_id=str(user_id), grant_id=str(grant_id))
