"""Failures of a connected account itself; each names its provider in the code (SL-8).

Rendered by the one handler of :class:`~src.core.external_providers.ExternalProviderError`:
``409 suno_not_connected`` and ``409 suno_reauth_required``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.core.external_providers import ExternalProviderError

if TYPE_CHECKING:
    from src.core.enums import ExternalProvider

__all__ = ["ExternalAccountError", "NotConnected", "ReauthRequired"]


class ExternalAccountError(ExternalProviderError):
    """Base: ``code`` is ``{provider}_{suffix}``."""

    status_code = 409
    suffix: str = "account_error"

    def __init__(self, provider: ExternalProvider) -> None:
        self.provider = provider
        self.code = f"{provider.value}_{self.suffix}"
        super().__init__()


class NotConnected(ExternalAccountError):
    """The user has not connected an account of this provider."""

    suffix = "not_connected"
    message = "Connect the account first."


class ReauthRequired(ExternalAccountError):
    """The provider no longer accepts the stored grant: the user connects again."""

    suffix = "reauth_required"
    message = "The connection has expired; connect the account again."
