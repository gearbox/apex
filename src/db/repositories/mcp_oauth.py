"""Data access for the MCP OAuth server, and the Apex side of its client and grant ports.

No method commits or flushes: every statement is sent as it is executed, inside the caller's
transaction.

**Lock order:** user row, then client row, then grant rows, then token rows.
``create_grant`` takes the user row ``FOR SHARE``, which conflicts with the ``FOR UPDATE`` of
``SessionTerminationService.terminate_all``: so either the new grant commits first and the
termination revokes it, or the termination commits first and no grant is created.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import delete, func, insert, select, update

from src.core.enums import McpGrantRevokedReason, McpTokenKind
from src.core.uid import new_id
from src.db.models.mcp_oauth import McpOAuthClient, McpOAuthGrant, McpOAuthToken
from src.db.models.user import User
from src.oauth_server import (
    AccessContext,
    RegisteredClient,
    Reused,
    Rotated,
    StoredToken,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import ColumnElement
    from sqlalchemy.ext.asyncio import AsyncSession

    from src.oauth_server import (
        NewGrant,
        NewToken,
        RefreshAttempt,
        RefreshRotation,
        RevocationReason,
    )

SessionsTerminatedSince = Callable[[UUID, datetime], Awaitable[bool]]
"""Whether every session of a user was ended at or after a moment."""


def _client_from_row(row: McpOAuthClient) -> RegisteredClient:
    return RegisteredClient(
        client_id=row.client_id,
        tenant=row.product_id,
        client_name=row.client_name,
        client_uri=row.client_uri,
        redirect_uris=tuple(row.redirect_uris),
        application_type=row.application_type,
        created_at=row.created_at,
    )


class McpOAuthRepository:
    """Implements ``ClientStore`` and ``GrantStore`` of :mod:`src.oauth_server`.

    A *tenant* of the server is a product id here; a *subject* is a user id.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        sessions_terminated_since: SessionsTerminatedSince | None = None,
    ) -> None:
        """Bind the repository to a session.

        Args:
            session: Caller-owned session.
            sessions_terminated_since: Needed by :meth:`create_grant`, to refuse a code
                whose approving session was ended before code exchange.
        """
        self._session = session
        self._sessions_terminated_since = sessions_terminated_since

    # -- clients --------------------------------------------------------

    async def add_client(self, client: RegisteredClient) -> None:
        """Store a newly registered client."""
        await self._session.execute(
            insert(McpOAuthClient).values(
                id=new_id(),
                product_id=client.tenant,
                client_id=client.client_id,
                client_name=client.client_name,
                client_uri=client.client_uri,
                redirect_uris=list(client.redirect_uris),
                application_type=client.application_type,
                created_at=client.created_at,
            )
        )

    async def get_client(self, client_id: str, *, tenant: str) -> RegisteredClient | None:
        """The client of this product, or ``None``."""
        row = await self._session.scalar(
            select(McpOAuthClient).where(
                McpOAuthClient.client_id == client_id, McpOAuthClient.product_id == tenant
            )
        )
        return None if row is None else _client_from_row(row)

    async def count_unused_clients(self) -> int:
        """Count every registered client that has never been authorized.

        The partial ``ix_mcp_oauth_clients_unused`` index covers this predicate and bounds
        the registration-capacity query without scanning client metadata.
        """
        return int(
            await self._session.scalar(
                select(func.count())
                .select_from(McpOAuthClient)
                .where(McpOAuthClient.last_authorized_at.is_(None))
            )
            or 0
        )

    # -- grants and tokens ----------------------------------------------

    async def create_grant(self, grant: NewGrant) -> str | None:
        """Supersede the live grant of this user and client, then create one.

        Returns:
            The new grant id; ``None`` (nothing written) when the user is not an active
            user of the product, ended the approving session before exchange, or the client is
            gone.

        Raises:
            RuntimeError: The repository was built without the session-termination check.
        """
        if self._sessions_terminated_since is None:
            raise RuntimeError("create_grant needs the session-termination check")
        user_id = UUID(grant.subject)
        locked = await self._session.scalar(
            select(User.id)
            .where(User.id == user_id, User.product_id == grant.tenant, User.is_active)
            .with_for_update(read=True)
        )
        # Asked under the lock: a termination that held it has committed by now.
        if locked is None or await self._sessions_terminated_since(
            user_id, grant.session_issued_at
        ):
            return None
        client_pk = await self._session.scalar(
            update(McpOAuthClient)
            .where(
                McpOAuthClient.client_id == grant.client_id,
                McpOAuthClient.product_id == grant.tenant,
            )
            .values(last_authorized_at=grant.created_at)
            .returning(McpOAuthClient.id)
            .execution_options(synchronize_session=False)
        )
        if client_pk is None:
            return None
        await self._revoke_where(
            McpOAuthGrant.user_id == user_id,
            McpOAuthGrant.client_pk == client_pk,
            reason=McpGrantRevokedReason.SUPERSEDED,
            now=grant.created_at,
        )
        grant_id = new_id()
        await self._session.execute(
            insert(McpOAuthGrant).values(
                id=grant_id,
                product_id=grant.tenant,
                user_id=user_id,
                client_pk=client_pk,
                scope=grant.scope,
                resource=grant.resource,
                created_at=grant.created_at,
                refresh_expires_at=grant.refresh_expires_at,
            )
        )
        return str(grant_id)

    async def add_token(self, token: NewToken) -> None:
        """Store a token's digest."""
        await self._session.execute(
            insert(McpOAuthToken).values(
                id=new_id(),
                product_id=token.tenant,
                grant_id=UUID(token.grant_id),
                kind=McpTokenKind(token.kind.value).value,
                token_hash=token.token_hash,
                created_at=token.created_at,
                expires_at=token.expires_at,
            )
        )

    async def rotate_refresh(self, attempt: RefreshAttempt) -> RefreshRotation:
        """Spend a refresh token with one conditional ``UPDATE``.

        The row lock of the update is what makes two concurrent refreshes of one token
        impossible: the second re-reads the row and finds it rotated.
        """
        grant_still_usable = (
            select(McpOAuthGrant.id)
            .join(McpOAuthClient, McpOAuthClient.id == McpOAuthGrant.client_pk)
            .join(User, User.id == McpOAuthGrant.user_id)
            .where(
                McpOAuthGrant.id == McpOAuthToken.grant_id,
                McpOAuthGrant.product_id == attempt.tenant,
                McpOAuthGrant.revoked_at.is_(None),
                McpOAuthGrant.resource == attempt.resource,
                McpOAuthClient.client_id == attempt.client_id,
                User.is_active,
            )
            .correlate(McpOAuthToken)
            .exists()
        )
        grant_id = await self._session.scalar(
            update(McpOAuthToken)
            .where(
                McpOAuthToken.token_hash == attempt.token_hash,
                McpOAuthToken.product_id == attempt.tenant,
                McpOAuthToken.kind == McpTokenKind.REFRESH,
                McpOAuthToken.rotated_at.is_(None),
                McpOAuthToken.expires_at > attempt.now,
                grant_still_usable,
            )
            .values(rotated_at=attempt.now)
            .returning(McpOAuthToken.grant_id)
            .execution_options(synchronize_session=False)
        )
        if grant_id is None:
            return await self._classify_refused_refresh(attempt)
        scope = await self._session.scalar(
            update(McpOAuthGrant)
            .where(McpOAuthGrant.id == grant_id, McpOAuthGrant.revoked_at.is_(None))
            .values(last_refreshed_at=attempt.now, refresh_expires_at=attempt.refresh_expires_at)
            .returning(McpOAuthGrant.scope)
            .execution_options(synchronize_session=False)
        )
        # ``None``: the grant was revoked while this waited for its row.
        return None if scope is None else Rotated(grant_id=str(grant_id), scope=scope)

    async def _classify_refused_refresh(self, attempt: RefreshAttempt) -> Reused | None:
        grant_id = await self._session.scalar(
            select(McpOAuthToken.grant_id)
            .join(McpOAuthGrant, McpOAuthGrant.id == McpOAuthToken.grant_id)
            .where(
                McpOAuthToken.token_hash == attempt.token_hash,
                McpOAuthToken.product_id == attempt.tenant,
                McpOAuthToken.kind == McpTokenKind.REFRESH,
                McpOAuthToken.rotated_at.is_not(None),
                McpOAuthGrant.revoked_at.is_(None),
            )
        )
        return None if grant_id is None else Reused(grant_id=str(grant_id))

    async def find_token(self, token_hash: str, *, tenant: str) -> StoredToken | None:
        """Whose token this is, expired or not."""
        row = (
            await self._session.execute(
                select(McpOAuthToken.grant_id, McpOAuthClient.client_id)
                .join(McpOAuthGrant, McpOAuthGrant.id == McpOAuthToken.grant_id)
                .join(McpOAuthClient, McpOAuthClient.id == McpOAuthGrant.client_pk)
                .where(McpOAuthToken.token_hash == token_hash, McpOAuthToken.product_id == tenant)
            )
        ).one_or_none()
        if row is None:
            return None
        grant_id, client_id = row
        return StoredToken(grant_id=str(grant_id), client_id=client_id)

    async def revoke_grant(
        self, grant_id: str, *, tenant: str, reason: RevocationReason, now: datetime
    ) -> None:
        """Revoke one grant; a revoked grant keeps its first reason."""
        await self._revoke_where(
            McpOAuthGrant.id == UUID(grant_id),
            McpOAuthGrant.product_id == tenant,
            reason=McpGrantRevokedReason(reason.value),
            now=now,
        )

    async def verify_access(
        self, token_hash: str, *, tenant: str, now: datetime
    ) -> AccessContext | None:
        """The context of an unexpired access token of a live grant and an active user."""
        row = (
            await self._session.execute(
                select(McpOAuthGrant, McpOAuthClient.client_id)
                .join(McpOAuthToken, McpOAuthToken.grant_id == McpOAuthGrant.id)
                .join(McpOAuthClient, McpOAuthClient.id == McpOAuthGrant.client_pk)
                .join(User, User.id == McpOAuthGrant.user_id)
                .where(
                    McpOAuthToken.token_hash == token_hash,
                    McpOAuthToken.product_id == tenant,
                    McpOAuthToken.kind == McpTokenKind.ACCESS,
                    McpOAuthToken.expires_at > now,
                    McpOAuthGrant.product_id == tenant,
                    McpOAuthGrant.revoked_at.is_(None),
                    User.product_id == tenant,
                    User.is_active,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        grant, client_id = row
        return AccessContext(
            tenant=tenant,
            subject=str(grant.user_id),
            client_id=client_id,
            grant_id=str(grant.id),
            scope=grant.scope,
            resource=grant.resource,
        )

    # -- the user's own connections ---------------------------------------

    async def _revoke_where(
        self,
        *conditions: ColumnElement[bool],
        reason: McpGrantRevokedReason,
        now: datetime,
    ) -> int:
        """Revoke the live grants matching ``conditions``; returns how many."""
        result = await self._session.execute(
            update(McpOAuthGrant)
            .where(*conditions, McpOAuthGrant.revoked_at.is_(None))
            .values(revoked_at=now, revoked_reason=reason.value)
            .returning(McpOAuthGrant.id)
            .execution_options(synchronize_session=False)
        )
        return len(result.all())

    async def revoke_user_grants(
        self, user_id: UUID, *, reason: McpGrantRevokedReason, now: datetime
    ) -> int:
        """Revoke every live grant of a user (a user belongs to exactly one product)."""
        return await self._revoke_where(McpOAuthGrant.user_id == user_id, reason=reason, now=now)

    async def revoke_user_grant(
        self,
        grant_id: UUID,
        *,
        user_id: UUID,
        product_id: str,
        reason: McpGrantRevokedReason,
        now: datetime,
    ) -> bool:
        """Revoke one live grant of this user; False for an unknown, revoked or foreign one."""
        revoked = await self._revoke_where(
            McpOAuthGrant.id == grant_id,
            McpOAuthGrant.user_id == user_id,
            McpOAuthGrant.product_id == product_id,
            reason=reason,
            now=now,
        )
        return revoked == 1

    async def list_active_grants(
        self, user_id: UUID, product_id: str, *, now: datetime
    ) -> Sequence[tuple[McpOAuthGrant, RegisteredClient]]:
        """The user's grants that can still be refreshed, newest first."""
        result = await self._session.execute(
            select(McpOAuthGrant, McpOAuthClient)
            .join(McpOAuthClient, McpOAuthClient.id == McpOAuthGrant.client_pk)
            .where(
                McpOAuthGrant.user_id == user_id,
                McpOAuthGrant.product_id == product_id,
                McpOAuthGrant.revoked_at.is_(None),
                McpOAuthGrant.refresh_expires_at > now,
            )
            .order_by(McpOAuthGrant.created_at.desc(), McpOAuthGrant.id.desc())
        )
        return [(grant, _client_from_row(client)) for grant, client in result.all()]

    # -- sweep ----------------------------------------------------------

    async def _delete_batch(
        self,
        model: type[McpOAuthClient | McpOAuthGrant | McpOAuthToken],
        *conditions: ColumnElement[bool],
        limit: int,
    ) -> int:
        doomed: Any = (
            select(model.id).where(*conditions).limit(limit).with_for_update(skip_locked=True)
        )
        result = await self._session.execute(
            delete(model)
            .where(model.id.in_(doomed))
            .returning(model.id)
            .execution_options(synchronize_session=False)
        )
        return len(result.all())

    async def delete_expired_tokens(self, *, expired_before: datetime, limit: int) -> int:
        """Delete up to ``limit`` tokens that expired before the moment."""
        return await self._delete_batch(
            McpOAuthToken, McpOAuthToken.expires_at < expired_before, limit=limit
        )

    async def delete_revoked_grants(self, *, revoked_before: datetime, limit: int) -> int:
        """Delete up to ``limit`` grants revoked before the moment (their tokens cascade)."""
        return await self._delete_batch(
            McpOAuthGrant, McpOAuthGrant.revoked_at < revoked_before, limit=limit
        )

    async def delete_unused_clients(self, *, created_before: datetime, limit: int) -> int:
        """Delete up to ``limit`` old clients that were never authorized."""
        return await self._delete_batch(
            McpOAuthClient,
            McpOAuthClient.last_authorized_at.is_(None),
            McpOAuthClient.created_at < created_before,
            limit=limit,
        )
