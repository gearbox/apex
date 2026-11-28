"""What a third-party OAuth provider's adapter and the account-link service say to each other.

An adapter under ``src/integrations/`` imports no app layer, and the account-link service
(``src/api/services/external_accounts``) knows no provider, so the types both sides need live here.
Tokens never appear in a ``repr``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

__all__ = ["ProviderInvalidGrantError", "ProviderUnauthorizedError", "TokenSet"]


@dataclass(frozen=True, slots=True)
class TokenSet:
    """The tokens of one successful code exchange or refresh."""

    access: str = field(repr=False)
    refresh: str = field(repr=False)
    expires_at: datetime
    """When the access token stops working (timezone-aware)."""
    scope: str | None
    """The granted scope string exactly as returned; ``None`` when the answer carried none."""


class ProviderInvalidGrantError(Exception):
    """The provider refused the grant (``invalid_grant``): the user has to connect again."""


class ProviderUnauthorizedError(Exception):
    """The provider refused the access token (401). A caller may refresh once and retry once."""
