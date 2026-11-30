"""Connected accounts at third-party services: encrypted tokens, their refresh and removal.

Generic: it names no provider's API. Each provider's OAuth client is handed in by wiring.
"""

from __future__ import annotations

from src.api.services.external_accounts.crypto import TokenCipher, TokenCipherError, token_aad
from src.api.services.external_accounts.errors import (
    ExternalAccountError,
    LinkRefused,
    NotConnected,
    ReauthRequired,
    ScopeRequired,
)
from src.api.services.external_accounts.service import (
    REFRESH_SKEW_S,
    DetachedGrant,
    ExternalAccountClosure,
    ExternalAccountService,
    ExternalOAuthClient,
    LinkStatus,
    granted_scopes,
)

__all__ = [
    "REFRESH_SKEW_S",
    "DetachedGrant",
    "ExternalAccountClosure",
    "ExternalAccountError",
    "ExternalAccountService",
    "ExternalOAuthClient",
    "LinkRefused",
    "LinkStatus",
    "NotConnected",
    "ReauthRequired",
    "ScopeRequired",
    "TokenCipher",
    "TokenCipherError",
    "granted_scopes",
    "token_aad",
]
