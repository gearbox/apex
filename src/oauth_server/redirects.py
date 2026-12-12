"""Redirect URI rules (RFC 8252 and RFC 6749 §3.1.2). Pure: no I/O.

A redirect URI is where an authorization code is sent, so the rules are strict and the
comparison is exact. The one freedom is the **port of a loopback redirect** (RFC 8252 §7.3):
a native client listens on whatever port is free.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import TYPE_CHECKING, Final
from urllib.parse import urlencode, urlsplit

from src.oauth_server.errors import ErrorCode, OAuthError
from src.oauth_server.policy import DENIED_SCHEMES

if TYPE_CHECKING:
    from collections.abc import Mapping

LOOPBACK_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})

_SCHEME: Final = re.compile(r"[a-z][a-z0-9+.-]*")
# Printable ASCII without space and backslash. A browser reads "\" as "/" in http(s) URLs,
# so "https://a.example\@b.example" would not mean what urlsplit reads in it.
_URI_CHARACTERS: Final = re.compile(r"[!-\[\]-~]+")


class RedirectKind(StrEnum):
    """Where a redirect URI leads."""

    WEB = "web"
    LOOPBACK = "loopback"
    APP = "app"


def _refused() -> OAuthError:
    return OAuthError(ErrorCode.INVALID_REDIRECT_URI, "A redirect URI is not allowed.")


def validate_redirect_uri(
    uri: str, *, denied_schemes: frozenset[str] = DENIED_SCHEMES
) -> RedirectKind:
    """Check one redirect URI and say what kind it is.

    Allowed: ``https`` to any host, ``http`` to a loopback host only, and a private-use
    scheme that is not on the deny list. Never a fragment, never userinfo.

    Args:
        uri: The URI exactly as the client sent it.
        denied_schemes: Schemes that may not be used as private-use schemes.

    Returns:
        The kind of the URI.

    Raises:
        OAuthError: ``invalid_redirect_uri``.
    """
    if not _URI_CHARACTERS.fullmatch(uri) or "#" in uri:
        raise _refused()
    scheme, colon, remainder = uri.partition(":")
    if not colon or not remainder or not _SCHEME.fullmatch(scheme):
        raise _refused()
    try:
        parts = urlsplit(uri)
        _ = parts.port  # a port that is not a number raises here
    except ValueError:
        raise _refused() from None
    if "@" in parts.netloc:
        raise _refused()
    if scheme == "https":
        if not parts.hostname:
            raise _refused()
        return RedirectKind.WEB
    if scheme == "http":
        if parts.hostname not in LOOPBACK_HOSTS:
            raise _refused()
        return RedirectKind.LOOPBACK
    if scheme in denied_schemes:
        raise _refused()
    return RedirectKind.APP


def _without_port(uri: str) -> str:
    """A validated loopback URI with its port cut out and everything else untouched."""
    parts = urlsplit(uri)
    netloc = parts.netloc
    if parts.port is not None or netloc.endswith(":"):
        netloc = netloc[: netloc.rindex(":")]
    prefix = f"{parts.scheme}://"
    return prefix + netloc + uri[len(prefix) + len(parts.netloc) :]


def redirect_matches(registered: str, presented: str) -> bool:
    """Whether a presented redirect URI is the registered one.

    Exact string comparison, except that two loopback URIs may differ in their port.
    ``localhost`` and ``127.0.0.1`` are not interchangeable.

    Args:
        registered: A URI the client registered.
        presented: The URI of this request.

    Returns:
        True when the code may be sent to ``presented``.
    """
    if registered == presented:
        return True
    try:
        both_loopback = (
            validate_redirect_uri(registered) is RedirectKind.LOOPBACK
            and validate_redirect_uri(presented) is RedirectKind.LOOPBACK
        )
    except OAuthError:
        return False
    return both_loopback and _without_port(registered) == _without_port(presented)


def append_query(uri: str, params: Mapping[str, str]) -> str:
    """Add query parameters to a URI that may already have a query.

    Args:
        uri: A URI without a fragment.
        params: Parameters to add, in order.

    Returns:
        The URI with the encoded parameters appended.
    """
    separator = "&" if "?" in uri else "?"
    return f"{uri}{separator}{urlencode(params)}"
