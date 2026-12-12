"""A small OAuth 2.1 authorization server for public clients.

Self-contained on purpose (it could become a library): it imports only the standard
library, ``msgspec``, ``structlog`` and itself, never a web framework, a database driver
or the application around it. The host implements the ports in :mod:`.ports`.
"""

from __future__ import annotations

from src.oauth_server.errors import (
    AuthorizeError,
    ErrorCode,
    OAuthError,
    RefreshReused,
)
from src.oauth_server.metadata import (
    AUTHORIZATION_PATH,
    AUTHORIZATION_SERVER_METADATA_PATH,
    PROTECTED_RESOURCE_METADATA_PREFIX,
    REGISTRATION_PATH,
    REVOCATION_PATH,
    TOKEN_PATH,
    authorization_server_metadata,
    protected_resource_metadata,
)
from src.oauth_server.model import (
    AccessContext,
    AuthorizationCode,
    ClientRegistration,
    IssuedTokens,
    NewGrant,
    NewToken,
    PendingAuthorization,
    RefreshAttempt,
    RefreshRotation,
    RegisteredClient,
    Reused,
    RevocationReason,
    Rotated,
    StoredToken,
    TokenKind,
)
from src.oauth_server.policy import ServerPolicy
from src.oauth_server.ports import (
    ClientStore,
    Clock,
    CodeStore,
    GrantStore,
    PendingAuthorizationStore,
    SecretFactory,
)
from src.oauth_server.redirects import (
    RedirectKind,
    append_query,
    redirect_matches,
    validate_redirect_uri,
)
from src.oauth_server.registration import registration_response
from src.oauth_server.server import AuthorizationServer

__all__ = [
    "AUTHORIZATION_PATH",
    "AUTHORIZATION_SERVER_METADATA_PATH",
    "PROTECTED_RESOURCE_METADATA_PREFIX",
    "REGISTRATION_PATH",
    "REVOCATION_PATH",
    "TOKEN_PATH",
    "AccessContext",
    "AuthorizationCode",
    "AuthorizationServer",
    "AuthorizeError",
    "ClientRegistration",
    "ClientStore",
    "Clock",
    "CodeStore",
    "ErrorCode",
    "GrantStore",
    "IssuedTokens",
    "NewGrant",
    "NewToken",
    "OAuthError",
    "PendingAuthorization",
    "PendingAuthorizationStore",
    "RedirectKind",
    "RefreshAttempt",
    "RefreshReused",
    "RefreshRotation",
    "RegisteredClient",
    "Reused",
    "RevocationReason",
    "Rotated",
    "SecretFactory",
    "ServerPolicy",
    "StoredToken",
    "TokenKind",
    "append_query",
    "authorization_server_metadata",
    "protected_resource_metadata",
    "redirect_matches",
    "registration_response",
    "validate_redirect_uri",
]
