"""Clients the consent page may call verified (D16).

Registration is open, so a client's own name proves nothing. What proves who receives the
authorization code is its redirect URIs: a client is verified only when **every** one of
them belongs to one known client. Entries come from observed clients only.

Loopback redirects are never listed: any program on the user's computer can use them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Sequence


@dataclass(frozen=True, slots=True)
class KnownClient:
    name: str
    redirect_uris: frozenset[str]


KNOWN_CLIENTS: Final = (
    KnownClient(
        name="Claude",
        redirect_uris=frozenset(
            {
                "https://claude.ai/api/mcp/auth_callback",
                "https://claude.com/api/mcp/auth_callback",
            }
        ),
    ),
)


def verified_name(redirect_uris: Sequence[str]) -> str | None:
    """The known client that owns all these redirect URIs, if one does.

    Args:
        redirect_uris: Every URI the client registered.
    """
    if not redirect_uris:
        return None
    return next(
        (client.name for client in KNOWN_CLIENTS if set(redirect_uris) <= client.redirect_uris),
        None,
    )
