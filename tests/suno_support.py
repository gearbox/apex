"""Shared fakes of the Suno link's two ports, and builders for its tests.

``FakeSunoOAuth`` stands for ``SunoOAuthClient`` and ``InMemorySunoLinkStore`` for the Redis flow
store (``take`` is atomic, like ``GETDEL``).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from src.api.services.external_accounts import ExternalAccountService, TokenCipher
from src.core.enums import ExternalProvider
from src.core.external_providers import TokenSet

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.oauth.models import SunoLinkFlow

__all__ = [
    "GRANTED_SCOPES",
    "KEY_A",
    "KEY_B",
    "FakeSunoOAuth",
    "InMemorySunoLinkStore",
    "make_accounts",
    "make_cipher",
    "token_set",
]

KEY_A = bytes(range(32))
KEY_B = bytes(range(32, 64))
# What the spike was granted: the requested scopes plus one Suno added unasked.
GRANTED_SCOPES = "api:v0 library:read download offline_access visuals"


def make_cipher(active: str = "a", *, ring: tuple[str, ...] = ("a",)) -> TokenCipher:
    keys = {"a": KEY_A, "b": KEY_B}
    return TokenCipher({key_id: keys[key_id] for key_id in ring}, active)


def token_set(
    *,
    access: str = "access-1",
    refresh: str = "refresh-1",
    expires_in: float = 900,
    scope: str | None = GRANTED_SCOPES,
    now: datetime | None = None,
) -> TokenSet:
    issued = now or datetime.now(UTC)
    return TokenSet(
        access=access,
        refresh=refresh,
        expires_at=issued + timedelta(seconds=expires_in),
        scope=scope,
    )


@dataclass
class FakeSunoOAuth:
    """A scripted authorization server.

    ``refresh`` numbers its answers (``access-2``, ``access-3``…) and rotates the refresh token.
    Set ``gate`` to hold a refresh inside the call until the test releases it.
    """

    refresh_error: Exception | None = None
    exchange_error: Exception | None = None
    revoke_error: Exception | None = None
    discovery_error: Exception | None = None
    exchange_tokens: TokenSet | None = None
    refresh_scope: str | None = None
    refresh_lifetime_s: float = 900
    gate: asyncio.Event | None = None
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    refreshes: list[str] = field(default_factory=list)
    exchanges: list[tuple[str, str]] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    on_revoke: Callable[[str], object] | None = None

    async def authorization_url(self, *, state: str, code_challenge: str) -> str:
        if self.discovery_error is not None:
            raise self.discovery_error
        query = urlencode({"state": state, "code_challenge": code_challenge})
        return f"https://suno.test/oauth/authorize/?{query}"

    async def exchange(self, code: str, verifier: str) -> TokenSet:
        self.exchanges.append((code, verifier))
        if self.exchange_error is not None:
            raise self.exchange_error
        return self.exchange_tokens or token_set()

    async def refresh(self, refresh_token: str) -> TokenSet:
        self.refreshes.append(refresh_token)
        self.entered.set()
        if self.gate is not None:
            await asyncio.wait_for(self.gate.wait(), 15)
        if self.refresh_error is not None:
            raise self.refresh_error
        number = len(self.refreshes) + 1
        return token_set(
            access=f"access-{number}",
            refresh=f"refresh-{number}",
            expires_in=self.refresh_lifetime_s,
            scope=self.refresh_scope,
        )

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)
        if self.on_revoke is not None:
            await self.on_revoke(token)  # type: ignore[misc]
        if self.revoke_error is not None:
            raise self.revoke_error


class InMemorySunoLinkStore:
    """``SunoLinkFlowStore`` over a dict; TTLs are recorded but not enforced."""

    def __init__(self) -> None:
        self.flows: dict[str, SunoLinkFlow] = {}
        self.ttls: dict[str, int] = {}

    async def put_suno_link(self, state: str, flow: SunoLinkFlow, ttl: int) -> None:
        self.flows[state] = flow
        self.ttls[state] = ttl

    async def take_suno_link(self, state: str) -> SunoLinkFlow | None:
        return self.flows.pop(state, None)


def make_accounts(
    sessions: async_sessionmaker[AsyncSession],
    oauth: FakeSunoOAuth,
    *,
    cipher: TokenCipher | None = None,
    now: Callable[[], datetime] | None = None,
) -> ExternalAccountService:
    return ExternalAccountService(
        sessions,
        cipher or make_cipher(),
        {ExternalProvider.SUNO: oauth},
        **({} if now is None else {"now": now}),
    )


async def link(
    accounts: ExternalAccountService, user_id: UUID, product_id: str = "synthara", **fields: object
) -> None:
    """Connect ``user_id``'s account with :func:`token_set` defaults overridden by ``fields``."""
    await accounts.link(user_id, product_id, ExternalProvider.SUNO, token_set(**fields))  # type: ignore[arg-type]
