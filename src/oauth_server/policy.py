"""What the authorization server allows: scopes, lifetimes and registration limits."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from datetime import timedelta

DENIED_SCHEMES: Final = frozenset(
    {
        "http",
        "javascript",
        "data",
        "file",
        "vbscript",
        "about",
        "blob",
        "filesystem",
        "ws",
        "wss",
        "ftp",
    }
)
"""Schemes that are never a private-use redirect scheme (``http`` has its own loopback rule)."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ServerPolicy:
    """The configuration of one authorization server.

    Attributes:
        scopes_supported: Every scope a client may ask for.
        default_scope: The scope of a request that names none.
        access_ttl: Lifetime of an access token.
        refresh_ttl: Lifetime of a refresh token (each rotation starts it again).
        code_ttl: Lifetime of an authorization code.
        request_ttl: How long a pending authorization waits for the user's decision.
        resource_name: Human name of the protected resource (RFC 9728).
        max_redirect_uris: Most redirect URIs one client may register.
        redirect_uri_max: Longest redirect URI, in characters.
        client_name_max: A longer client name is cut here.
        client_uri_max: A longer client URI is dropped.
        denied_schemes: Schemes refused as private-use redirect schemes.
    """

    scopes_supported: tuple[str, ...]
    default_scope: str
    access_ttl: timedelta
    refresh_ttl: timedelta
    code_ttl: timedelta
    request_ttl: timedelta
    resource_name: str
    max_redirect_uris: int = 5
    redirect_uri_max: int = 512
    client_name_max: int = 128
    client_uri_max: int = 512
    denied_schemes: frozenset[str] = DENIED_SCHEMES
