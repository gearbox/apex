"""Pending authorizations and authorization codes in Redis.

Both are short-lived and single use: written with ``SET … EX`` and consumed with ``GETDEL``
(atomic, so two requests cannot both spend one). A Redis failure raises: there is no
fallback to memory or to Postgres. A code is stored under its hash, never under itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import msgspec
import structlog

from src.api.security.utils import hash_token
from src.oauth_server import AuthorizationCode, PendingAuthorization

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import timedelta

    from redis.asyncio import Redis

PENDING_PREFIX: Final = "mcp:authz:"
CODE_PREFIX: Final = "mcp:code:"
logger = structlog.get_logger(__name__)


def _decode[T](raw: bytes | str | None, type_: type[T]) -> T | None:
    return None if raw is None else msgspec.json.decode(raw, type=type_)


class RedisPendingAuthorizationStore:
    """``PendingAuthorizationStore`` over Redis."""

    def __init__(self, client_factory: Callable[[], Redis]) -> None:
        """Bind the store to a Redis pool.

        Args:
            client_factory: Returns a client on the operational pool.
        """
        self._client_factory = client_factory

    async def put(self, pending: PendingAuthorization, *, ttl: timedelta) -> None:
        """Keep a request for ``ttl``."""
        await self._client_factory().set(
            PENDING_PREFIX + pending.request_id, msgspec.json.encode(pending), ex=ttl
        )

    async def get(self, request_id: str) -> PendingAuthorization | None:
        """Read a request without spending it."""
        raw = await self._client_factory().get(PENDING_PREFIX + request_id)
        return _decode(raw, PendingAuthorization)

    async def take(self, request_id: str) -> PendingAuthorization | None:
        """Read and remove a request."""
        raw = await self._client_factory().getdel(PENDING_PREFIX + request_id)
        return _decode(raw, PendingAuthorization)


class RedisCodeStore:
    """``CodeStore`` over Redis."""

    def __init__(self, client_factory: Callable[[], Redis]) -> None:
        """Bind the store to a Redis pool.

        Args:
            client_factory: Returns a client on the operational pool.
        """
        self._client_factory = client_factory

    async def put(self, code: str, approved: AuthorizationCode, *, ttl: timedelta) -> None:
        """Keep a code for ``ttl``."""
        await self._client_factory().set(
            CODE_PREFIX + hash_token(code), msgspec.json.encode(approved), ex=ttl
        )

    async def take(self, code: str) -> AuthorizationCode | None:
        """Read and remove a code; undecodable codes from an older schema are spent."""
        raw = await self._client_factory().getdel(CODE_PREFIX + hash_token(code))
        try:
            return _decode(raw, AuthorizationCode)
        except msgspec.DecodeError:
            # The renamed session timestamp deliberately invalidates codes written by an
            # older deployment. They are short lived, single-use credentials, so surface
            # the schema change as invalid_grant instead of a 500.
            logger.info("mcp.oauth.code.undecodable")
            return None
