"""Connected accounts: store, use, refresh and remove a user's tokens at a provider (SL-2).

**This is the one service that owns its transactions.** It holds a session *factory*, not the
request session, because a provider such as Suno rotates the refresh token on every refresh: the new
pair is committed before anyone uses it, so it survives whatever happens to the caller's own
transaction afterwards. A caller therefore asks for a token **before** its own writes.

Refresh protocol, in one short transaction of its own:

1. lock the link row (``FOR UPDATE``);
2. decide again under the lock whether a refresh is still needed - another request may just have
   done it, and then its token is the answer;
3. call the provider, store both new tokens, commit.

So concurrent requests of one user make **one** refresh call. ``invalid_grant`` stores
``reauth_required``; a provider that cannot answer leaves the row unchanged. A crash between the
provider's answer and the commit loses the new refresh token, which ends in ``reauth_required`` on
the next use (rare, and the user connects again).

Tokens are never logged, returned in a status or put in an exception.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol

import structlog

from src.api.services.external_accounts.crypto import TokenCipherError, token_aad
from src.api.services.external_accounts.errors import (
    LinkRefused,
    NotConnected,
    ReauthRequired,
    ScopeRequired,
)
from src.core.enums import ExternalLinkStatus, ExternalProvider
from src.core.external_providers import (
    ProviderInvalidGrantError,
    ProviderScopeInsufficientError,
    ProviderUnauthorizedError,
)
from src.db.repositories.external_account import ExternalAccountLinkRepository
from src.db.repositories.user import UserRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from src.api.services.external_accounts.crypto import TokenCipher
    from src.core.external_providers import TokenSet
    from src.db.models.external_account import ExternalAccountLink

__all__ = [
    "REFRESH_SKEW_S",
    "DetachedGrant",
    "ExternalAccountClosure",
    "ExternalAccountService",
    "ExternalOAuthClient",
    "LinkStatus",
    "granted_scopes",
]

logger = structlog.get_logger(__name__)

REFRESH_SKEW_S: Final = 60
"""A token with less than this long to live is refreshed before it is used."""


class ExternalOAuthClient(Protocol):
    """What the account service needs from a provider's OAuth client."""

    async def refresh(self, refresh_token: str) -> TokenSet:
        """A new token pair.

        Raises:
            ProviderInvalidGrantError: The refresh token is no longer accepted.
        """
        ...

    async def revoke(self, token: str) -> None:
        """Best effort."""
        ...


def granted_scopes(scopes: str | None) -> frozenset[str]:
    """The scopes of an OAuth scope string (space-separated, RFC 6749 §3.3); the one reader of
    such a string, so no caller splits one itself."""
    return frozenset((scopes or "").split())


@dataclass(frozen=True, slots=True)
class LinkStatus:
    """A connection as the owner may see it: never a token."""

    status: ExternalLinkStatus
    scopes: str
    connected_at: datetime

    def has_scope(self, scope: str) -> bool:
        """Whether the stored grant includes ``scope`` (it may still need a re-connect:
        ``status``)."""
        return scope in granted_scopes(self.scopes)


@dataclass(frozen=True, slots=True)
class _AccessToken:
    value: str = field(repr=False)
    version: datetime
    """The ``updated_at`` of the row the token was read from."""
    grant: datetime
    """The ``created_at`` that identifies the connected grant across token refreshes."""


@dataclass(frozen=True, slots=True)
class DetachedGrant:
    """The refresh token of a grant Apex does not keep (a deleted or replaced link's, or one
    whose link was never stored), still to be revoked at the provider."""

    provider: ExternalProvider
    refresh_token: str = field(repr=False)


class ExternalAccountService:
    """Tokens of connected accounts. Safe to share: it keeps no per-request state."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        cipher: TokenCipher,
        oauth_clients: Mapping[ExternalProvider, ExternalOAuthClient],
        *,
        required_scopes: Mapping[ExternalProvider, frozenset[str]],
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Args:
        sessions: ``DatabaseManager.session_factory``.
        cipher: The token key ring.
        oauth_clients: Each connectable provider's OAuth client.
        required_scopes: The scopes each provider needs for its link to be usable.
        now: Clock of the refresh decision.
        """
        self._sessions = sessions
        self._cipher = cipher
        self._clients = oauth_clients
        self._required_scopes = required_scopes
        self._now = now

    async def link(
        self, user_id: UUID, product_id: str, provider: ExternalProvider, tokens: TokenSet
    ) -> None:
        """Store a freshly granted token pair; connecting again replaces the link, and the
        grant it replaces is revoked after the commit (best effort).

        This is the one writer of links, so the rule that a closed account holds none is kept
        here: the user row is share-locked and checked in the transaction that writes the link
        (users row, then link row; see ``UserRepository.lock_active_for_link``).

        An exception from here means ``tokens`` were not stored (short of a commit whose answer
        was lost), so the caller may revoke them: nothing after the commit raises one.

        Raises:
            LinkRefused: ``user_id`` is not an active user of ``product_id``. Nothing is written.
        """
        aad = token_aad(provider, user_id, product_id)
        access, key_id = self._cipher.seal(tokens.access, aad)
        refresh, _ = self._cipher.seal(tokens.refresh, aad)
        replaced: DetachedGrant | None = None
        async with self._sessions() as session, session.begin():
            if not await UserRepository(session).lock_active_for_link(user_id, product_id):
                raise LinkRefused(provider)
            previous = await ExternalAccountLinkRepository(session).upsert(
                user_id=user_id,
                product_id=product_id,
                provider=provider,
                scopes=tokens.scope or "",
                access_token_enc=access,
                refresh_token_enc=refresh,
                access_expires_at=tokens.expires_at,
                key_id=key_id,
            )
            if previous is not None:
                replaced = self.grant_of(previous)
        self._log("external_account.linked", user_id, provider)
        # After the commit, outside any transaction. Only the replaced row's token: Apex keeps
        # one grant per user and provider.
        if replaced is not None:
            await self.revoke(replaced)

    async def status(
        self, user_id: UUID, product_id: str, provider: ExternalProvider
    ) -> LinkStatus | None:
        """The connection's state, or ``None`` when nothing is connected."""
        row = await self._read(user_id, product_id, provider)
        if row is None:
            return None
        return LinkStatus(
            status=self._effective_status(row),
            scopes=row.scopes,
            connected_at=row.created_at,
        )

    async def require_scope(
        self, user_id: UUID, product_id: str, provider: ExternalProvider, scope: str
    ) -> None:
        """Make sure a working connection includes ``scope``. A read: the provider is not called.

        Raises:
            NotConnected: Nothing is connected.
            ReauthRequired: The grant is no longer accepted.
            ScopeRequired: The grant does not include ``scope``.
        """
        link = await self.status(user_id, product_id, provider)
        if link is None:
            raise NotConnected(provider)
        if link.status is ExternalLinkStatus.REAUTH_REQUIRED:
            raise ReauthRequired(provider)
        if not link.has_scope(scope):
            raise ScopeRequired(provider, scope)

    async def unlink(self, user_id: UUID, product_id: str, provider: ExternalProvider) -> None:
        """Delete the link, then revoke its grant at the provider (best effort). Idempotent."""
        grant: DetachedGrant | None = None
        async with self._sessions() as session, session.begin():
            links = ExternalAccountLinkRepository(session)
            row = await links.lock(user_id=user_id, product_id=product_id, provider=provider)
            if row is None:
                return
            grant = self.grant_of(row)
            await links.delete(user_id=user_id, product_id=product_id, provider=provider)
        self._log("external_account.unlinked", user_id, provider)
        # After the commit, outside any transaction.
        if grant is not None:
            await self.revoke(grant)

    def grant_of(self, row: ExternalAccountLink) -> DetachedGrant | None:
        """The grant of a link that is being deleted or replaced, to revoke after the commit.

        ``None`` when its token can no longer be read (its key left the ring): the row is deleted
        or replaced either way, only the revocation is lost.
        """
        provider = ExternalProvider(row.provider)
        aad = token_aad(provider, row.user_id, row.product_id)
        try:
            token = self._cipher.open(row.refresh_token_enc, row.key_id, aad)
        except TokenCipherError:
            logger.warning("external_account.grant_unreadable", provider=provider.value)
            return None
        return DetachedGrant(provider=provider, refresh_token=token)

    async def revoke(self, grant: DetachedGrant) -> None:
        """Ask the provider to revoke a grant Apex does not keep. Never raises."""
        client = self._clients.get(grant.provider)
        if client is None:
            return
        try:
            await client.revoke(grant.refresh_token)
        except Exception as exc:
            logger.warning(
                "external_account.revoke_failed",
                provider=grant.provider.value,
                exc_type=type(exc).__name__,
            )

    async def valid_access_token(
        self, user_id: UUID, product_id: str, provider: ExternalProvider
    ) -> str:
        """An access token with at least :data:`REFRESH_SKEW_S` to live.

        Raises:
            NotConnected: Nothing is connected.
            ReauthRequired: The grant is no longer accepted.
            ExternalProviderError: The provider could not refresh it now.
        """
        return (await self._current_token(user_id, product_id, provider)).value

    async def force_refresh(
        self,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        *,
        read_at: datetime,
    ) -> str:
        """Refresh although the token has not expired: the provider refused it.

        Args:
            read_at: The ``updated_at`` of the row the refused token was read from. If the row has
                moved since, another request already refreshed it and its token is returned.

        Raises:
            NotConnected, ReauthRequired, ExternalProviderError: As :meth:`valid_access_token`.
        """
        return (await self._refresh(user_id, product_id, provider, refused=read_at)).value

    async def call_with_token[T](
        self,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        call: Callable[[str], Awaitable[T]],
    ) -> T:
        """Run ``call`` with a valid token; after a 401, refresh once and retry once.

        Every call to a provider goes through here, so no call site repeats the rule. ``call`` is
        run at most twice and must be safe to repeat after a 401 (a refused request did nothing).

        Raises:
            NotConnected: Nothing is connected.
            ReauthRequired: The grant is not accepted, or a second 401 followed the refresh.
            ExternalProviderError: Anything else ``call`` or the refresh raised.
        """
        token = await self._current_token(user_id, product_id, provider)
        try:
            try:
                return await call(token.value)
            except ProviderUnauthorizedError:
                token = await self._refresh(user_id, product_id, provider, refused=token.version)
            try:
                return await call(token.value)
            except ProviderUnauthorizedError:
                self._log("external_account.refused_twice", user_id, provider)
                raise ReauthRequired(provider) from None
        except ProviderScopeInsufficientError:
            # ``token`` is the one the refusing call used; refresh reassigns it before retry.
            marked = await self._mark_reauth(
                user_id, product_id, provider, connected_at=token.grant
            )
            logger.info(
                "external_account.scope_insufficient",
                user_id=str(user_id),
                provider=provider.value,
                marked=marked,
            )
            raise ReauthRequired(provider) from None

    # -- internals --------------------------------------------------------------------------

    async def _mark_reauth(
        self,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        *,
        connected_at: datetime,
    ) -> bool:
        async with self._sessions() as session, session.begin():
            return await ExternalAccountLinkRepository(session).mark_grant_reauth(
                user_id=user_id,
                product_id=product_id,
                provider=provider,
                connected_at=connected_at,
            )

    async def _read(
        self, user_id: UUID, product_id: str, provider: ExternalProvider
    ) -> ExternalAccountLink | None:
        async with self._sessions() as session:
            return await ExternalAccountLinkRepository(session).get(
                user_id=user_id, product_id=product_id, provider=provider
            )

    async def _current_token(
        self, user_id: UUID, product_id: str, provider: ExternalProvider
    ) -> _AccessToken:
        row = self._usable(await self._read(user_id, product_id, provider), provider)
        if self._fresh(row):
            return self._stored_token(row, provider)
        return await self._refresh(user_id, product_id, provider, refused=None)

    async def _refresh(
        self,
        user_id: UUID,
        product_id: str,
        provider: ExternalProvider,
        *,
        refused: datetime | None,
    ) -> _AccessToken:
        """The refresh, in its own transaction.

        ``refused`` is ``None`` for an expiring token (skipped if the row is fresh by now), else the
        version of a token the provider refused (skipped if the row has changed since).
        """
        refreshed: tuple[_AccessToken, str] | None = None
        async with self._sessions() as session, session.begin():
            links = ExternalAccountLinkRepository(session)
            row = self._usable(
                await links.lock(user_id=user_id, product_id=product_id, provider=provider),
                provider,
            )
            if self._fresh(row) if refused is None else row.updated_at != refused:
                return self._stored_token(row, provider)
            aad = token_aad(provider, user_id, product_id)
            stored = self._cipher.open(row.refresh_token_enc, row.key_id, aad)
            try:
                tokens = await self._clients[provider].refresh(stored)
            except ProviderInvalidGrantError:
                await links.set_status(
                    user_id=user_id,
                    product_id=product_id,
                    provider=provider,
                    status=ExternalLinkStatus.REAUTH_REQUIRED,
                )
            else:
                access, key_id = self._cipher.seal(tokens.access, aad)
                refresh, _ = self._cipher.seal(tokens.refresh, aad)
                refreshed_scopes = row.scopes if tokens.scope is None else tokens.scope
                version = await links.update_tokens(
                    user_id=user_id,
                    product_id=product_id,
                    provider=provider,
                    access_token_enc=access,
                    refresh_token_enc=refresh,
                    access_expires_at=tokens.expires_at,
                    key_id=key_id,
                    # A refresh answer without a scope keeps the granted one.
                    scopes=refreshed_scopes,
                )
                refreshed = (_AccessToken(tokens.access, version, row.created_at), refreshed_scopes)
        # Committed either way, before anyone sees the outcome.
        if refreshed is None:
            self._log("external_account.reauth_required", user_id, provider)
            raise ReauthRequired(provider)
        token, refreshed_scopes = refreshed
        if self._missing_scopes(provider, refreshed_scopes):
            self._log("external_account.reauth_required", user_id, provider)
            raise ReauthRequired(provider)
        self._log("external_account.refreshed", user_id, provider)
        return token

    def _fresh(self, row: ExternalAccountLink) -> bool:
        return row.access_expires_at - self._now() >= timedelta(seconds=REFRESH_SKEW_S)

    def _stored_token(self, row: ExternalAccountLink, provider: ExternalProvider) -> _AccessToken:
        aad = token_aad(provider, row.user_id, row.product_id)
        return _AccessToken(
            self._cipher.open(row.access_token_enc, row.key_id, aad), row.updated_at, row.created_at
        )

    def _missing_scopes(self, provider: ExternalProvider, scopes: str | None) -> frozenset[str]:
        return self._required_scopes.get(provider, frozenset()) - granted_scopes(scopes)

    def _effective_status(self, row: ExternalAccountLink) -> ExternalLinkStatus:
        status = ExternalLinkStatus(row.status)
        if status is ExternalLinkStatus.REAUTH_REQUIRED or self._missing_scopes(
            ExternalProvider(row.provider), row.scopes
        ):
            return ExternalLinkStatus.REAUTH_REQUIRED
        return status

    def _usable(
        self, row: ExternalAccountLink | None, provider: ExternalProvider
    ) -> ExternalAccountLink:
        if row is None:
            raise NotConnected(provider)
        if self._effective_status(row) is ExternalLinkStatus.REAUTH_REQUIRED:
            raise ReauthRequired(provider)
        return row

    @staticmethod
    def _log(event: str, user_id: UUID, provider: ExternalProvider) -> None:
        logger.info(event, user_id=str(user_id), provider=provider.value)


class ExternalAccountClosure:
    """Disconnecting every account of a user who is closing theirs (SL-2: revoke best effort).

    Self-closure only deactivates the user row, so the ``users`` cascade never runs: the links have
    to be deleted explicitly. They are deleted **in the closure's own transaction**, whether or not
    any provider is switched on (``accounts`` is ``None`` then and nothing can be revoked). The
    grants are revoked afterwards, once the caller has committed.
    """

    def __init__(self, session: AsyncSession, accounts: ExternalAccountService | None) -> None:
        self._links = ExternalAccountLinkRepository(session)
        self._accounts = accounts

    async def detach(self, user_id: UUID) -> list[DetachedGrant]:
        """Delete the user's links. Never commits.

        Returns:
            The grants to revoke after the commit.
        """
        rows = await self._links.delete_all_for_user(user_id)
        if rows:
            logger.info("external_account.detached", user_id=str(user_id), count=len(rows))
        if self._accounts is None:
            return []
        return [grant for row in rows if (grant := self._accounts.grant_of(row)) is not None]

    async def revoke(self, grants: list[DetachedGrant]) -> None:
        """Best effort; call only after the commit. Never raises."""
        if self._accounts is None:
            return
        for grant in grants:
            await self._accounts.revoke(grant)
