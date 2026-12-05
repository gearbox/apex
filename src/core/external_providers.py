"""What a third-party provider's adapter and the rest of Apex say to each other.

An adapter under ``src/integrations/`` imports no app layer, and the account-link service
(``src/api/services/external_accounts``) knows no provider, so the types both sides need live here:
the tokens of an OAuth grant, the two refusals the account service acts on, and the base of every
client-facing failure of a connected account. Tokens never appear in a ``repr``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    "ExternalProviderError",
    "ProviderInvalidGrantError",
    "ProviderScopeInsufficientError",
    "ProviderUnauthorizedError",
    "TokenSet",
]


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


class ProviderScopeInsufficientError(Exception):
    """The grant lacks a required scope; the user must connect again, not refresh."""


class ExternalProviderError(Exception):
    """A client-facing failure of a connected third-party account.

    One handler in ``src/api/app.py`` renders every subclass: ``code``, ``status_code``,
    ``message``, an optional ``detail`` and an optional ``Retry-After``. **Messages are static and
    nothing the provider sent is ever carried**: no response text, id, title or URL.
    """

    code: str = "external_provider_error"
    status_code: int = 502
    message: str = "The connected service failed."

    def __init__(
        self, *, detail: dict[str, object] | None = None, retry_after: int | None = None
    ) -> None:
        super().__init__(self.code)
        self.detail = detail
        self.retry_after = retry_after
        """Seconds for the ``Retry-After`` header; ``None`` sends none."""
