"""Helpers of the MCP integration tests: the server over the real repository."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final
from urllib.parse import parse_qs, urlsplit

from sqlalchemy import select

from src.api.dependencies.mcp import ApexSecretFactory, build_repository
from src.api.services.token_revocation import TokenRevocationService
from src.db.models.mcp_oauth import McpOAuthGrant
from src.oauth_server import AuthorizationServer
from tests.oauth_server_fakes import (
    CHALLENGE,
    CLAUDE_CALLBACK,
    POLICY,
    VERIFIER,
    FakeClock,
    MemoryCodes,
    MemoryPending,
)

if TYPE_CHECKING:
    from datetime import datetime, timedelta
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.oauth_server import AccessContext, IssuedTokens

PRODUCT: Final = "synthara"
ISSUER: Final = "https://api.synthara.app"
RESOURCE: Final = f"{ISSUER}/mcp"


class FakeStoreRedis:
    """The three commands the pending-request and code stores send."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.ttls: dict[str, timedelta] = {}

    async def set(self, key: str, value: Any, *, ex: timedelta) -> None:
        self.data[key] = value
        self.ttls[key] = ex

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def getdel(self, key: str) -> Any:
        return self.data.pop(key, None)


def no_revocation() -> TokenRevocationService:
    """No Redis: no user's sessions were ever ended."""
    return TokenRevocationService(None, max_token_ttl_seconds=0)


class McpFlow:
    """One user's journey through the server, on one database session.

    Pending requests and codes are kept in memory (shared between flows that are given the
    same stores); grants and tokens are in PostgreSQL.
    """

    def __init__(
        self,
        session: AsyncSession,
        user_id: UUID,
        *,
        clock: FakeClock | None = None,
        pending: MemoryPending | None = None,
        codes: MemoryCodes | None = None,
        revocation: TokenRevocationService | None = None,
        product_id: str = PRODUCT,
    ) -> None:
        self.session = session
        self.user_id = user_id
        self.product_id = product_id
        self.clock = clock or FakeClock()
        self.pending = pending or MemoryPending()
        self.codes = codes or MemoryCodes()
        self.repository = build_repository(session, revocation or no_revocation())
        self.server = AuthorizationServer(
            policy=POLICY,
            clients=self.repository,
            pending=self.pending,
            codes=self.codes,
            grants=self.repository,
            clock=self.clock,
            secrets=ApexSecretFactory(),
        )

    async def register(self, name: str = "Claude") -> str:
        body = f'{{"client_name": "{name}", "redirect_uris": ["{CLAUDE_CALLBACK}"]}}'
        client = await self.server.register(body.encode(), tenant=self.product_id)
        return client.client_id

    async def approve(self, client_id: str, *, session_issued_at: datetime | None = None) -> str:
        """Ask and consent; returns the authorization code."""
        pending = await self.server.begin_authorization(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": CLAUDE_CALLBACK,
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "resource": RESOURCE,
                "state": "s1",
            },
            tenant=self.product_id,
            resource=RESOURCE,
        )
        redirect = await self.server.decide(
            pending.request_id,
            tenant=self.product_id,
            subject=str(self.user_id),
            approve=True,
            issuer=ISSUER,
            session_issued_at=session_issued_at or self.clock.now(),
        )
        assert redirect is not None
        return parse_qs(urlsplit(redirect).query)["code"][0]

    async def exchange(self, client_id: str, code: str) -> IssuedTokens:
        return await self.server.exchange(
            {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": CLAUDE_CALLBACK,
                "code_verifier": VERIFIER,
            },
            tenant=self.product_id,
            resource=RESOURCE,
        )

    async def connect(self, client_id: str) -> IssuedTokens:
        return await self.exchange(client_id, await self.approve(client_id))

    async def refresh(self, client_id: str, refresh_token: str) -> IssuedTokens:
        return await self.server.exchange(
            {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token},
            tenant=self.product_id,
            resource=RESOURCE,
        )

    async def authenticate(self, token: str, *, tenant: str | None = None) -> AccessContext | None:
        return await self.server.authenticate(
            token, tenant=tenant or self.product_id, resource=RESOURCE
        )

    async def grant(self, grant_id: str) -> McpOAuthGrant:
        """The grant row as it is now."""
        query = select(McpOAuthGrant).where(McpOAuthGrant.id == grant_id)
        return (
            await self.session.execute(query.execution_options(populate_existing=True))
        ).scalar_one()
