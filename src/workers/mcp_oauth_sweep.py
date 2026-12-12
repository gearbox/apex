"""Periodic clean-up of the MCP OAuth server's tables.

Deletes tokens that expired over a day ago, grants revoked long ago (their tokens cascade)
and registered clients that were never authorized. Nothing live is touched.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import structlog

from src.db.repositories.mcp_oauth import McpOAuthRepository
from src.workers.base import PeriodicWorker

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from redis.asyncio import Redis

    from src.db.session import DatabaseManager

logger = structlog.get_logger(__name__)

SWEEP_BATCH_SIZE: Final = 500
_EXPIRED_TOKEN_GRACE: Final = timedelta(days=1)


class McpOAuthSweepWorker(PeriodicWorker):
    """Deletes what the MCP OAuth server no longer needs, in short batches."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        *,
        interval: int,
        revoked_grant_retention: timedelta,
        unused_client_ttl: timedelta,
        batch_size: int = SWEEP_BATCH_SIZE,
        redis_enabled: bool = False,
        redis_client_factory: Callable[[], Redis],
    ) -> None:
        """Configure the sweep.

        Args:
            db_manager: Database manager for creating sessions.
            interval: Seconds between runs.
            revoked_grant_retention: How long a revoked grant is kept.
            unused_client_ttl: How long a never-authorized client is kept.
            batch_size: Most rows one transaction deletes.
            redis_enabled: Whether Redis is configured (enables the leader lease).
            redis_client_factory: Returns a client for the lease.
        """
        super().__init__(
            name="mcp_oauth_sweep",
            interval_seconds=interval,
            jitter_seconds=5.0,
            redis_enabled=redis_enabled,
            redis_client_factory=redis_client_factory,
        )
        self._db_manager = db_manager
        self._revoked_grant_retention = revoked_grant_retention
        self._unused_client_ttl = unused_client_ttl
        self._batch_size = batch_size

    async def run_once(self) -> None:
        """Delete everything that is due. Exceptions propagate to the base loop."""
        now = datetime.now(UTC)
        tokens = await self._drain(
            lambda repo: repo.delete_expired_tokens(
                expired_before=now - _EXPIRED_TOKEN_GRACE, limit=self._batch_size
            )
        )
        grants = await self._drain(
            lambda repo: repo.delete_revoked_grants(
                revoked_before=now - self._revoked_grant_retention, limit=self._batch_size
            )
        )
        clients = await self._drain(
            lambda repo: repo.delete_unused_clients(
                created_before=now - self._unused_client_ttl, limit=self._batch_size
            )
        )
        logger.info("mcp.sweep.completed", tokens=tokens, grants=grants, clients=clients)

    async def _drain(self, delete_batch: Callable[[McpOAuthRepository], Awaitable[int]]) -> int:
        """Delete batch after batch, each in its own transaction."""
        total = 0
        while True:
            async with self._db_manager.session() as session:
                deleted = await delete_batch(McpOAuthRepository(session))
            total += deleted
            if deleted < self._batch_size:
                return total
