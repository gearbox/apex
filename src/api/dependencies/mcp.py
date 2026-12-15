"""Wiring of the MCP authorization server and the services behind it (request-scoped).

The providers are registered in ``common.dependencies``. This module never imports
``common``: what it needs from there arrives as a dependency or an argument.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from litestar import Request  # noqa: TC002 - read by Litestar at runtime
from litestar.exceptions import NotAuthorizedException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - read by Litestar at runtime

from src.api.mcp.principal import PRINCIPAL_STATE_KEY, McpPrincipal
from src.api.security.mcp import MCP_RESOURCE_NAME, MCP_SCOPE_STUDIO_READ
from src.api.security.utils import hash_token
from src.api.services.mcp.catalog import StudioCatalogService
from src.api.services.mcp.consent import McpConsentService
from src.api.services.mcp.redis_stores import RedisCodeStore, RedisPendingAuthorizationStore
from src.api.services.token_revocation import (
    TokenRevocationService,  # noqa: TC001 - read by Litestar at runtime
)
from src.core.config import Settings  # noqa: TC001 - read by Litestar at runtime
from src.core.redis import get_operational_redis_client
from src.db.repositories.mcp_oauth import McpOAuthRepository
from src.db.repositories.studio import (
    StudioArtistMemoryRepository,
    StudioArtistRepository,
    StudioProjectRepository,
    StudioTrackRepository,
)
from src.db.repositories.studio_search import StudioSearchRepository
from src.db.repositories.studio_suno import StudioSunoRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.db.repositories.studio_track_release import StudioTrackReleaseRepository
from src.db.repositories.user import UserRepository
from src.oauth_server import AuthorizationServer, ServerPolicy

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractAsyncContextManager
    from uuid import UUID

    from src.db.repositories.mcp_oauth import SessionsTerminatedSince
    from src.oauth_server import AccessContext


class SystemClock:
    """The wall clock."""

    def now(self) -> datetime:
        """The current UTC time."""
        return datetime.now(UTC)


class ApexSecretFactory:
    """Random identifiers and secrets. The prefixes make a leaked one recognisable."""

    def client_id(self) -> str:
        """A new public client id."""
        return f"mcpc_{secrets.token_urlsafe(24)}"

    def request_id(self) -> str:
        """A new id of a pending authorization."""
        return secrets.token_urlsafe(32)

    def authorization_code(self) -> str:
        """A new authorization code."""
        return f"mcp_ac_{secrets.token_urlsafe(32)}"

    def access_token(self) -> str:
        """A new access token."""
        return f"mcp_at_{secrets.token_urlsafe(32)}"

    def refresh_token(self) -> str:
        """A new refresh token."""
        return f"mcp_rt_{secrets.token_urlsafe(32)}"

    def digest(self, secret: str) -> str:
        """The hash a token is stored under."""
        return hash_token(secret)


def build_server_policy(settings: Settings) -> ServerPolicy:
    """The authorization server's scopes and lifetimes, from settings."""
    return ServerPolicy(
        scopes_supported=(MCP_SCOPE_STUDIO_READ,),
        default_scope=MCP_SCOPE_STUDIO_READ,
        access_ttl=timedelta(seconds=settings.mcp_access_token_ttl_seconds),
        refresh_ttl=timedelta(days=settings.mcp_refresh_token_ttl_days),
        code_ttl=timedelta(seconds=settings.mcp_authorization_code_ttl_seconds),
        request_ttl=timedelta(seconds=settings.mcp_authorization_request_ttl_seconds),
        resource_name=MCP_RESOURCE_NAME,
    )


def _sessions_terminated_since(revocation: TokenRevocationService) -> SessionsTerminatedSince:
    async def terminated_since(user_id: UUID, moment: datetime) -> bool:
        # The same comparison access tokens are refused by: issued at or before the epoch.
        epoch = await revocation.get_current_epoch(user_id)
        return epoch is not None and int(moment.timestamp()) <= epoch

    return terminated_since


def build_repository(
    session: AsyncSession, revocation: TokenRevocationService
) -> McpOAuthRepository:
    """The MCP OAuth repository of one session."""
    return McpOAuthRepository(
        session, sessions_terminated_since=_sessions_terminated_since(revocation)
    )


def build_authorization_server(
    session: AsyncSession, settings: Settings, *, revocation: TokenRevocationService
) -> AuthorizationServer:
    """The authorization server bound to one database session.

    Args:
        session: The caller's session; the server never commits it.
        settings: Scopes and lifetimes.
        revocation: Says whether the user's sessions were ended after an approval.
    """
    repository = build_repository(session, revocation)
    return AuthorizationServer(
        policy=build_server_policy(settings),
        clients=repository,
        pending=RedisPendingAuthorizationStore(get_operational_redis_client),
        codes=RedisCodeStore(get_operational_redis_client),
        grants=repository,
        clock=SystemClock(),
        secrets=ApexSecretFactory(),
    )


class McpTokenVerifier:
    """Verifies bearer tokens for the MCP guard, outside of dependency injection.

    A guard cannot be given a session, and an MCP response may stream for a long time, so
    each verification opens a session of its own and closes it before returning.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        revocation: TokenRevocationService,
        session_scope: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    ) -> None:
        """Wire the verifier.

        Args:
            settings: The server policy's source.
            revocation: Passed to the authorization server.
            session_scope: Opens a session that is closed on exit.
        """
        self._settings = settings
        self._revocation = revocation
        self._session_scope = session_scope

    async def authenticate(
        self, access_token: str, *, tenant: str, resource: str
    ) -> AccessContext | None:
        """Who the token acts for on this resource, or ``None``."""
        async with self._session_scope() as session:
            server = build_authorization_server(
                session, self._settings, revocation=self._revocation
            )
            return await server.authenticate(access_token, tenant=tenant, resource=resource)


def get_mcp_authorization_server(
    session: AsyncSession, settings: Settings, token_revocation_service: TokenRevocationService
) -> AuthorizationServer:
    """Provide the authorization server per request."""
    return build_authorization_server(session, settings, revocation=token_revocation_service)


def get_mcp_consent_service(
    session: AsyncSession, mcp_authorization_server: AuthorizationServer
) -> McpConsentService:
    """Provide the consent and connections service per request."""
    return McpConsentService(
        server=mcp_authorization_server,
        repository=McpOAuthRepository(session),
        clock=SystemClock(),
    )


def get_mcp_principal(request: Request[Any, Any, Any]) -> McpPrincipal:
    """Who the bearer guard authenticated.

    Raises:
        NotAuthorizedException: No guard put a principal on the request.
    """
    principal: McpPrincipal | None = request.state.get(PRINCIPAL_STATE_KEY)
    if principal is None:
        raise NotAuthorizedException()
    return principal


async def get_studio_catalog_service(session: AsyncSession) -> StudioCatalogService:
    """Provide the MCP read side after making the request transaction read-only."""
    await session.execute(text("SET TRANSACTION READ ONLY"))
    return StudioCatalogService(
        session=session,
        users=UserRepository(session),
        artists=StudioArtistRepository(session),
        memories=StudioArtistMemoryRepository(session),
        projects=StudioProjectRepository(session),
        tracks=StudioTrackRepository(session),
        track_audio=StudioTrackAudioRepository(session),
        releases=StudioTrackReleaseRepository(session),
        suno=StudioSunoRepository(session),
        search=StudioSearchRepository(session),
    )
