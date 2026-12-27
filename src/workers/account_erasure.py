"""Periodic erasure of closed accounts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.workers.base import PeriodicWorker

if TYPE_CHECKING:
    from collections.abc import Callable

    from redis.asyncio import Redis

    from src.api.services.account_erasure import AccountErasureService


class AccountErasureIncompleteError(RuntimeError):
    """Some accounts that are due could not be erased; the log names them."""


class AccountErasureWorker(PeriodicWorker):
    """Runs :class:`AccountErasureService` under the leader lease."""

    def __init__(
        self,
        *,
        service: AccountErasureService,
        interval: int,
        redis_enabled: bool = False,
        redis_client_factory: Callable[[], Redis],
    ) -> None:
        super().__init__(
            name="account_erasure",
            interval_seconds=interval,
            jitter_seconds=30.0,
            redis_enabled=redis_enabled,
            redis_client_factory=redis_client_factory,
        )
        self._service = service

    async def run_once(self) -> None:
        """Erase what is due.

        Raises:
            AccountErasureIncompleteError: An account could not be erased. The failed tick turns
                the worker unhealthy, which is how an operator learns of it before the deadline.
        """
        result = await self._service.run()
        if result.failed:
            raise AccountErasureIncompleteError(f"{result.failed} account(s) not erased")
