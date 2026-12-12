"""Value types of the authorization server.

A *tenant* is whatever the host application scopes its users by. A *subject* is the id of
a user of one tenant. Both are opaque strings here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime  # noqa: TC003 - a host that stores these values resolves it
from enum import StrEnum

DEFAULT_GRANT_TYPES: tuple[str, ...] = ("authorization_code", "refresh_token")
DEFAULT_RESPONSE_TYPES: tuple[str, ...] = ("code",)


class TokenKind(StrEnum):
    """What a stored token may be used for."""

    ACCESS = "access"
    REFRESH = "refresh"


class RevocationReason(StrEnum):
    """Why the server itself revokes a grant."""

    REFRESH_REUSE = "refresh_reuse"
    CLIENT_REVOKED = "client_revoked"


@dataclass(frozen=True, slots=True, kw_only=True)
class ClientRegistration:
    """A validated dynamic client registration request (RFC 7591)."""

    client_name: str | None
    client_uri: str | None
    redirect_uris: tuple[str, ...]
    application_type: str | None
    grant_types: tuple[str, ...]
    response_types: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class RegisteredClient:
    """A registered public client.

    ``grant_types`` and ``response_types`` only shape the registration answer: a store need
    not keep them, because the server supports exactly one set.
    """

    client_id: str
    tenant: str
    client_name: str | None
    client_uri: str | None
    redirect_uris: tuple[str, ...]
    application_type: str | None
    created_at: datetime
    grant_types: tuple[str, ...] = DEFAULT_GRANT_TYPES
    response_types: tuple[str, ...] = DEFAULT_RESPONSE_TYPES


@dataclass(frozen=True, slots=True, kw_only=True)
class PendingAuthorization:
    """A validated authorization request waiting for the user's decision."""

    request_id: str
    tenant: str
    client_id: str
    redirect_uri: str
    scope: str
    resource: str
    state: str | None
    code_challenge: str
    expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class AuthorizationCode:
    """What an approved authorization code stands for."""

    tenant: str
    subject: str
    client_id: str
    redirect_uri: str
    scope: str
    resource: str
    code_challenge: str
    session_issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class NewGrant:
    """A grant about to be stored, at the exchange of an authorization code."""

    tenant: str
    subject: str
    client_id: str
    scope: str
    resource: str
    session_issued_at: datetime
    created_at: datetime
    refresh_expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class NewToken:
    """A token about to be stored. Only its digest ever reaches a store."""

    tenant: str
    grant_id: str
    kind: TokenKind
    token_hash: str
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class RefreshAttempt:
    """The one conditional rotation of a presented refresh token."""

    tenant: str
    token_hash: str
    client_id: str
    resource: str
    now: datetime
    refresh_expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class Rotated:
    """The refresh token was live and is now spent."""

    grant_id: str
    scope: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Reused:
    """The refresh token had already been rotated, and its grant is still live."""

    grant_id: str


RefreshRotation = Rotated | Reused | None
"""``None``: unknown, expired, revoked, or presented by another client or resource."""


@dataclass(frozen=True, slots=True, kw_only=True)
class StoredToken:
    """Whose a presented token is (RFC 7009 needs no more)."""

    grant_id: str
    client_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class IssuedTokens:
    """A successful token answer. The only place the raw tokens exist."""

    access_token: str
    refresh_token: str
    expires_in: int
    scope: str
    grant_id: str
    client_id: str

    def body(self) -> dict[str, str | int]:
        """The RFC 6749 §5.1 response body."""
        return {
            "access_token": self.access_token,
            "token_type": "Bearer",
            "expires_in": self.expires_in,
            "refresh_token": self.refresh_token,
            "scope": self.scope,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class AccessContext:
    """Who a valid access token acts for."""

    tenant: str
    subject: str
    client_id: str
    grant_id: str
    scope: str
    resource: str
