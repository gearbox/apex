"""Discovery documents (RFC 8414 and RFC 9728) and the endpoint paths they announce. Pure."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from src.oauth_server.model import DEFAULT_GRANT_TYPES, DEFAULT_RESPONSE_TYPES

if TYPE_CHECKING:
    from src.oauth_server.policy import ServerPolicy

AUTHORIZATION_PATH: Final = "/oauth/authorize"
TOKEN_PATH: Final = "/oauth/token"  # noqa: S105 - a URL path, not a secret
REGISTRATION_PATH: Final = "/oauth/register"
REVOCATION_PATH: Final = "/oauth/revoke"
AUTHORIZATION_SERVER_METADATA_PATH: Final = "/.well-known/oauth-authorization-server"
PROTECTED_RESOURCE_METADATA_PREFIX: Final = "/.well-known/oauth-protected-resource"
"""RFC 9728 §3.1: the resource's own path follows this prefix."""


def authorization_server_metadata(issuer: str, policy: ServerPolicy) -> dict[str, object]:
    """The authorization server metadata document (RFC 8414).

    Dynamic registration only: no ``client_id_metadata_document_supported``.

    Args:
        issuer: The issuer identifier, an origin without a trailing slash.
        policy: The server's policy.
    """
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}{AUTHORIZATION_PATH}",
        "token_endpoint": f"{issuer}{TOKEN_PATH}",
        "registration_endpoint": f"{issuer}{REGISTRATION_PATH}",
        "revocation_endpoint": f"{issuer}{REVOCATION_PATH}",
        "response_types_supported": list(DEFAULT_RESPONSE_TYPES),
        "grant_types_supported": list(DEFAULT_GRANT_TYPES),
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(policy.scopes_supported),
        "authorization_response_iss_parameter_supported": True,
    }


def protected_resource_metadata(
    resource: str, issuer: str, policy: ServerPolicy
) -> dict[str, object]:
    """The protected resource metadata document (RFC 9728).

    Args:
        resource: The resource identifier.
        issuer: The authorization server of the resource.
        policy: The server's policy.
    """
    return {
        "resource": resource,
        "authorization_servers": [issuer],
        "scopes_supported": list(policy.scopes_supported),
        "bearer_methods_supported": ["header"],
        "resource_name": policy.resource_name,
    }
