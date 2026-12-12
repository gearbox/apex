"""Dynamic client registration (RFC 7591) for public clients. Pure: no I/O.

Registration is open (anyone may call it), so everything a client sends is bounded or
dropped here, and unknown fields are ignored.
"""

from __future__ import annotations

import unicodedata
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import msgspec

from src.oauth_server.errors import ErrorCode, OAuthError
from src.oauth_server.model import (
    DEFAULT_GRANT_TYPES,
    DEFAULT_RESPONSE_TYPES,
    ClientRegistration,
)
from src.oauth_server.redirects import validate_redirect_uri

if TYPE_CHECKING:
    from src.oauth_server.model import RegisteredClient
    from src.oauth_server.policy import ServerPolicy


class _RegistrationBody(msgspec.Struct):
    redirect_uris: list[str] | None = None
    client_name: str | None = None
    client_uri: str | None = None
    application_type: str | None = None
    token_endpoint_auth_method: str | None = None
    grant_types: list[str] | None = None
    response_types: list[str] | None = None


def _metadata_refused(description: str) -> OAuthError:
    return OAuthError(ErrorCode.INVALID_CLIENT_METADATA, description)


def _clean_name(name: str | None, *, limit: int) -> str | None:
    """Without control, format and unassigned characters, so a name cannot disguise itself."""
    if name is None:
        return None
    visible = "".join(char for char in name if not unicodedata.category(char).startswith("C"))
    return visible.strip()[:limit].strip() or None


def _clean_uri(uri: str | None, *, limit: int) -> str | None:
    """An ``http(s)`` home page, or nothing. It is stored and never fetched."""
    if uri is None or len(uri) > limit or not (uri.isascii() and uri.isprintable()):
        return None
    try:
        parts = urlsplit(uri)
    except ValueError:
        return None
    return uri if parts.scheme in {"http", "https"} and parts.hostname else None


def _subset(
    requested: list[str] | None, supported: tuple[str, ...], description: str
) -> tuple[str, ...]:
    if not requested:
        return supported
    if not set(requested) <= set(supported):
        raise _metadata_refused(description)
    return tuple(dict.fromkeys(requested))


def parse_registration(body: bytes, policy: ServerPolicy) -> ClientRegistration:
    """Validate a registration request.

    Args:
        body: The raw JSON body.
        policy: Limits and denied schemes.

    Returns:
        The accepted metadata.

    Raises:
        OAuthError: ``invalid_client_metadata`` or ``invalid_redirect_uri``.
    """
    try:
        request = msgspec.json.decode(body, type=_RegistrationBody)
    except (msgspec.DecodeError, UnicodeDecodeError, RecursionError):
        raise _metadata_refused("The body is not a client registration object.") from None

    if request.token_endpoint_auth_method not in (None, "none"):
        raise _metadata_refused("Only public clients (auth method 'none') are supported.")
    grant_types = _subset(
        request.grant_types, DEFAULT_GRANT_TYPES, "A grant type is not supported."
    )
    response_types = _subset(
        request.response_types, DEFAULT_RESPONSE_TYPES, "A response type is not supported."
    )

    uris = request.redirect_uris or []
    if not 1 <= len(uris) <= policy.max_redirect_uris:
        raise OAuthError(
            ErrorCode.INVALID_REDIRECT_URI, "The number of redirect URIs is not allowed."
        )
    for uri in uris:
        if len(uri) > policy.redirect_uri_max:
            raise OAuthError(ErrorCode.INVALID_REDIRECT_URI, "A redirect URI is too long.")
        validate_redirect_uri(uri, denied_schemes=policy.denied_schemes)

    application_type = request.application_type
    return ClientRegistration(
        client_name=_clean_name(request.client_name, limit=policy.client_name_max),
        client_uri=_clean_uri(request.client_uri, limit=policy.client_uri_max),
        redirect_uris=tuple(uris),
        application_type=application_type if application_type in ("web", "native") else None,
        grant_types=grant_types,
        response_types=response_types,
    )


def registration_response(client: RegisteredClient) -> dict[str, object]:
    """The RFC 7591 §3.2.1 answer: a public client, so never a ``client_secret``.

    Args:
        client: The client as registered.
    """
    body: dict[str, object] = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "redirect_uris": list(client.redirect_uris),
        "grant_types": list(client.grant_types),
        "response_types": list(client.response_types),
        "token_endpoint_auth_method": "none",
    }
    optional = {
        "client_name": client.client_name,
        "client_uri": client.client_uri,
        "application_type": client.application_type,
    }
    body.update({name: value for name, value in optional.items() if value is not None})
    return body
