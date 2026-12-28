"""Erasing closed accounts: which are due, and the delete itself."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import and_, delete, exists, func, or_, select, update

from src.core.enums import TERMINAL_GPU_SESSION_STATUSES
from src.db.models.billing import TokenAccount, TokenTransaction
from src.db.models.gpu_session import GpuSession
from src.db.models.storage import GenerationJob
from src.db.models.user import User

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy import ColumnElement, CursorResult
    from sqlalchemy.ext.asyncio import AsyncSession


def _due(closed_before: datetime) -> ColumnElement[bool]:
    return (
        User.is_active.is_(False)
        & (User.closed_at < closed_before)
        & User.erasure_hold_reason.is_(None)
    )


class AccountErasureRepository:
    """Reads and deletes in the caller's transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_due(self, closed_before: datetime) -> Sequence[UUID]:
        """Closed accounts to erase, the longest closed first."""
        result = await self._session.execute(
            select(User.id).where(_due(closed_before)).order_by(User.closed_at)
        )
        return result.scalars().all()

    async def lock_due(self, user_id: UUID, closed_before: datetime) -> bool:
        """Lock the user row and say whether it is still due (a hold may have been set since)."""
        result = await self._session.execute(
            select(User.id).where(User.id == user_id, _due(closed_before)).with_for_update()
        )
        return result.scalar_one_or_none() is not None

    async def has_live_gpu_session(self, user_id: UUID) -> bool:
        """Whether a GPU node may still be running for this user.

        A session can be ``stopped`` or ``failed`` although destroying its instance didn't succeed.
        Its row holds the only copy of the instance id, so it stays until the destruction is
        confirmed. ``OrphanedTunnelCleanupWorker`` keeps trying for closed accounts.
        """
        result = await self._session.execute(
            select(
                exists().where(
                    GpuSession.user_id == user_id,
                    or_(
                        GpuSession.status.not_in(tuple(TERMINAL_GPU_SESSION_STATUSES)),
                        and_(
                            GpuSession.vastai_instance_id.is_not(None),
                            GpuSession.vastai_instance_destroyed_at.is_(None),
                        ),
                    ),
                )
            )
        )
        return bool(result.scalar_one())

    async def erase(self, user_id: UUID) -> None:
        """Delete the user and everything that belongs to them.

        ``ON DELETE CASCADE`` from ``users`` does nearly all of it. The statements before it remove
        what holds a token account and would refuse the cascade. ``test_account_erasure_schema``
        fails when a new foreign key would refuse it too.

        Raises:
            IntegrityError: Something that must survive still points at the user: a payment, an
                organization they own, or a staff action.
        """
        # The one exception the ledger's immutability trigger makes (migration 077), for this
        # transaction and this user only.
        await self._session.execute(
            select(func.set_config("apex.erasing_user", str(user_id), True))
        )
        accounts = select(TokenAccount.id).where(TokenAccount.user_id == user_id)
        await self._session.execute(
            update(GenerationJob)
            .where(GenerationJob.user_id == user_id)
            .values(debit_transaction_id=None)
        )
        await self._session.execute(delete(GpuSession).where(GpuSession.user_id == user_id))
        await self._session.execute(
            delete(TokenTransaction).where(TokenTransaction.account_id.in_(accounts))
        )
        # What the user did on an organization's account stays with the organization, unnamed.
        await self._session.execute(
            update(TokenTransaction)
            .where(TokenTransaction.created_by == user_id)
            .values(created_by=None)
        )
        await self._session.execute(delete(User).where(User.id == user_id))

    async def set_hold(self, user_id: UUID, reason: str | None) -> bool:
        """Set or clear the hold. False when there is no such user."""
        result = await self._session.execute(
            update(User).where(User.id == user_id).values(erasure_hold_reason=reason)
        )
        return bool(cast("CursorResult[Any]", result).rowcount)
