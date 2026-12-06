"""Data access for ``external_account_links``.

Core statements only; this repository never ``flush()``es or ``commit()``s. Every read and write of
one link filters the owner's ``user_id`` **and** ``product_id``. Locking and post-write reads use
``populate_existing``.

``updated_at`` is written with ``clock_timestamp()``: it moves on every change, including two in one
transaction, so a caller can tell whether the row changed since it read a token from it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.core.enums import ExternalLinkStatus
from src.core.uid import new_id
from src.db.models.external_account import ExternalAccountLink

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy import ColumnElement
    from sqlalchemy.engine import CursorResult
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.core.enums import ExternalProvider

__all__ = ["ExternalAccountLinkRepository"]

_OWNER_PROVIDER = "uq_external_account_links_owner_provider"


class ExternalAccountLinkRepository:
    """Connected accounts, one per user, product and provider."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _owned(
        user_id: UUID, product_id: str, provider: ExternalProvider
    ) -> tuple[ColumnElement[bool], ...]:
        return (
            ExternalAccountLink.user_id == user_id,
            ExternalAccountLink.product_id == product_id,
            ExternalAccountLink.provider == provider.value,
        )

    async def get(
        self, *, user_id: UUID, product_id: str, provider: ExternalProvider
    ) -> ExternalAccountLink | None:
        result = await self._session.execute(
            select(ExternalAccountLink)
            .where(*self._owned(user_id, product_id, provider))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def lock(
        self, *, user_id: UUID, product_id: str, provider: ExternalProvider
    ) -> ExternalAccountLink | None:
        """``SELECT … FOR UPDATE`` the link: serializes refreshes and the unlink."""
        result = await self._session.execute(
            select(ExternalAccountLink)
            .where(*self._owned(user_id, product_id, provider))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def upsert(
        self,
        *,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        scopes: str,
        access_token_enc: bytes,
        refresh_token_enc: bytes,
        access_expires_at: datetime,
        key_id: str,
    ) -> ExternalAccountLink | None:
        """Connect, or connect again: the row is replaced and ``active``.

        Insert first, and replace only on a conflict. Two first connections of one user both find
        no row to lock, but only one of them inserts: the other waits for it in its own insert,
        then locks and reads what it wrote. So no row is ever overwritten unread, and the caller
        needs no lock of its own for that.

        Returns:
            ``None`` for a new link, else the replaced row **as it was**: its ``refresh_token_enc``
            under ``key_id`` is the only record left of a grant the provider still honours.
        """
        values = {
            "scopes": scopes,
            "access_token_enc": access_token_enc,
            "refresh_token_enc": refresh_token_enc,
            "access_expires_at": access_expires_at,
            "key_id": key_id,
            "status": ExternalLinkStatus.ACTIVE.value,
        }
        insert = (
            pg_insert(ExternalAccountLink)
            .values(
                id=new_id(),
                user_id=user_id,
                product_id=product_id,
                provider=provider.value,
                **values,
            )
            .on_conflict_do_nothing(constraint=_OWNER_PROVIDER)
            .returning(ExternalAccountLink.id)
        )
        while True:
            if (await self._session.execute(insert)).scalar_one_or_none() is not None:
                return None
            previous = await self.lock(user_id=user_id, product_id=product_id, provider=provider)
            if previous is not None:
                break
            # Disconnected between the two statements: there is room to insert now.
        await self._session.execute(
            update(ExternalAccountLink)
            .where(*self._owned(user_id, product_id, provider))
            .values(**values, created_at=func.now(), updated_at=func.clock_timestamp())
            # ``previous`` keeps what it was read with.
            .execution_options(synchronize_session=False)
        )
        return previous

    async def update_tokens(
        self,
        *,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        access_token_enc: bytes,
        refresh_token_enc: bytes,
        access_expires_at: datetime,
        key_id: str,
        scopes: str,
    ) -> datetime:
        """Store a refreshed token pair; returns the row's new ``updated_at``. The caller holds
        the row lock."""
        result = await self._session.execute(
            update(ExternalAccountLink)
            .where(*self._owned(user_id, product_id, provider))
            .values(
                access_token_enc=access_token_enc,
                refresh_token_enc=refresh_token_enc,
                access_expires_at=access_expires_at,
                key_id=key_id,
                scopes=scopes,
                updated_at=func.clock_timestamp(),
            )
            .returning(ExternalAccountLink.updated_at)
            .execution_options(synchronize_session=False)
        )
        return result.scalar_one()

    async def set_status(
        self,
        *,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        status: ExternalLinkStatus,
    ) -> None:
        await self._session.execute(
            update(ExternalAccountLink)
            .where(*self._owned(user_id, product_id, provider))
            .values(status=status.value, updated_at=func.clock_timestamp())
            .execution_options(synchronize_session=False)
        )

    async def mark_grant_reauth(
        self,
        *,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        connected_at: datetime,
    ) -> bool:
        """Mark the active grant connected at ``connected_at`` for reconnecting.

        Returns ``False`` when that grant is gone, was replaced, or is already marked.
        """
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                update(ExternalAccountLink)
                .where(
                    *self._owned(user_id, product_id, provider),
                    ExternalAccountLink.created_at == connected_at,
                    ExternalAccountLink.status == ExternalLinkStatus.ACTIVE.value,
                )
                .values(
                    status=ExternalLinkStatus.REAUTH_REQUIRED.value,
                    updated_at=func.clock_timestamp(),
                )
                .execution_options(synchronize_session=False)
            ),
        )
        return result.rowcount == 1

    async def delete(self, *, user_id: UUID, product_id: str, provider: ExternalProvider) -> None:
        await self._session.execute(
            delete(ExternalAccountLink)
            .where(*self._owned(user_id, product_id, provider))
            .execution_options(synchronize_session=False)
        )

    async def delete_all_for_user(self, user_id: UUID) -> Sequence[ExternalAccountLink]:
        """Delete every link of a closing account, returning what was deleted.

        A user row belongs to one product, so its id alone is the whole scope.
        """
        result = await self._session.execute(
            delete(ExternalAccountLink)
            .where(ExternalAccountLink.user_id == user_id)
            .returning(ExternalAccountLink)
            .execution_options(synchronize_session=False)
        )
        return result.scalars().all()
