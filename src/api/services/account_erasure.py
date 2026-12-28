"""Erase accounts some time after their owner closed them.

Closing only deactivates an account, so mistakes and running work have time to settle. This is what
makes the privacy policy's promise true: erased within 30 days after closure.

Files go first, then the rows in one transaction. Nobody can reach a closed account, so a missing
file harms no one, and the user row is what makes a failed erasure run again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

import structlog
from sqlalchemy.exc import DBAPIError

from src.db.integrity import constraint_name
from src.db.repositories.account_erasure import AccountErasureRepository

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger(__name__)


class LiveGpuSessionError(RuntimeError):
    """A GPU node may still be running; its row is what the sweeps use to destroy it."""

    def __init__(self) -> None:
        super().__init__("a GPU session is live, or its instance is not confirmed destroyed")


class UserFiles(Protocol):
    """Where a user's files are."""

    async def delete_user_files(self, user_id: UUID) -> int:
        """Delete every file of the user, or raise ``StorageError``."""
        ...


@dataclass(frozen=True, slots=True)
class ErasureResult:
    """What one run did."""

    erased: int
    failed: int


class AccountErasureService:
    """Erases every account that is due. One account's failure doesn't stop the others."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        files: UserFiles,
        delay_days: int,
    ) -> None:
        self._session_factory = session_factory
        self._files = files
        self._delay = timedelta(days=delay_days)

    async def run(self) -> ErasureResult:
        """Erase the accounts closed longer ago than the delay."""
        closed_before = datetime.now(UTC) - self._delay
        async with self._session_factory() as session:
            due = await AccountErasureRepository(session).list_due(closed_before)

        erased = failed = 0
        for user_id in due:
            try:
                erased += await self._erase(user_id, closed_before)
            except DBAPIError as exc:
                failed += 1
                logger.error(  # noqa: TRY400 - the statement would log column values
                    "account_erasure.blocked",
                    user_id=str(user_id),
                    constraint=constraint_name(exc),
                )
            except Exception:  # whatever it is, the accounts after this one still have a deadline
                failed += 1
                logger.exception("account_erasure.failed", user_id=str(user_id))
        if due:
            logger.info("account_erasure.run", due=len(due), erased=erased, failed=failed)
        return ErasureResult(erased=erased, failed=failed)

    async def _erase(self, user_id: UUID, closed_before: datetime) -> bool:
        async with self._session_factory() as session:
            if await AccountErasureRepository(session).has_live_gpu_session(user_id):
                raise LiveGpuSessionError

        files = await self._files.delete_user_files(user_id)
        async with self._session_factory.begin() as session:
            repository = AccountErasureRepository(session)
            if not await repository.lock_due(user_id, closed_before):
                return False
            await repository.erase(user_id)
        logger.info("account_erasure.erased", user_id=str(user_id), files=files)
        return True
