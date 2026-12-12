"""What the authorization server needs from its host: storage, time and secrets."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from datetime import datetime, timedelta

    from src.oauth_server.model import (
        AccessContext,
        AuthorizationCode,
        NewGrant,
        NewToken,
        PendingAuthorization,
        RefreshAttempt,
        RefreshRotation,
        RegisteredClient,
        RevocationReason,
        StoredToken,
    )


class ClientStore(Protocol):
    """Registered clients."""

    async def add_client(self, client: RegisteredClient) -> None:
        """Store a newly registered client."""
        ...

    async def get_client(self, client_id: str, *, tenant: str) -> RegisteredClient | None:
        """The client of this tenant, or ``None``."""
        ...


class PendingAuthorizationStore(Protocol):
    """Authorization requests waiting for a decision. Entries expire on their own."""

    async def put(self, pending: PendingAuthorization, *, ttl: timedelta) -> None:
        """Keep a request for ``ttl``."""
        ...

    async def get(self, request_id: str) -> PendingAuthorization | None:
        """Read a request without spending it."""
        ...

    async def take(self, request_id: str) -> PendingAuthorization | None:
        """Read and remove a request in one atomic step."""
        ...


class CodeStore(Protocol):
    """Authorization codes. The store decides how the secret code becomes a key."""

    async def put(self, code: str, approved: AuthorizationCode, *, ttl: timedelta) -> None:
        """Keep a code for ``ttl``."""
        ...

    async def take(self, code: str) -> AuthorizationCode | None:
        """Read and remove a code in one atomic step."""
        ...


class GrantStore(Protocol):
    """Grants and their tokens. Tokens are stored and looked up by digest only."""

    async def create_grant(self, grant: NewGrant) -> str | None:
        """Supersede any live grant of the same subject and client, then create one.

        Also records that the client has been authorized. Everything happens in the
        caller's transaction.

        The grant's ``session_issued_at`` is the issuance time of the session that approved
        its code. The host refuses it if that session was terminated before exchange.

        Returns:
            The new grant's id, or ``None`` when the subject or the client may no longer
            be granted access (nothing is written then).
        """
        ...

    async def add_token(self, token: NewToken) -> None:
        """Store a token's digest."""
        ...

    async def rotate_refresh(self, attempt: RefreshAttempt) -> RefreshRotation:
        """Spend a refresh token **once**, with a single conditional write.

        Two concurrent attempts with the same token must not both succeed. A successful
        rotation also moves the grant's ``refresh_expires_at``.
        """
        ...

    async def find_token(self, token_hash: str, *, tenant: str) -> StoredToken | None:
        """Whose token this is, expired or not; ``None`` when unknown."""
        ...

    async def revoke_grant(
        self, grant_id: str, *, tenant: str, reason: RevocationReason, now: datetime
    ) -> None:
        """Revoke a grant and with it every token it issued. A revoked grant is left as is."""
        ...

    async def verify_access(
        self, token_hash: str, *, tenant: str, now: datetime
    ) -> AccessContext | None:
        """The context of an unexpired **access** token of a live grant and subject."""
        ...


class Clock(Protocol):
    """The current time."""

    def now(self) -> datetime:
        """An aware UTC datetime."""
        ...


class SecretFactory(Protocol):
    """Mints identifiers and secrets, and hashes the secrets for storage."""

    def client_id(self) -> str:
        """A new public client id."""
        ...

    def request_id(self) -> str:
        """A new unguessable id of a pending authorization."""
        ...

    def authorization_code(self) -> str:
        """A new authorization code."""
        ...

    def access_token(self) -> str:
        """A new access token."""
        ...

    def refresh_token(self) -> str:
        """A new refresh token."""
        ...

    def digest(self, secret: str) -> str:
        """The one-way hash under which a token is stored."""
        ...
