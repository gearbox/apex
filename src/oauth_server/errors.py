"""Errors of the authorization server, in the shapes OAuth 2.1 gives them.

Every description is a fixed sentence: never user input and never a token.
"""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    """``error`` values of RFC 6749, RFC 7591 and RFC 8707."""

    INVALID_REQUEST = "invalid_request"
    INVALID_CLIENT = "invalid_client"
    INVALID_GRANT = "invalid_grant"
    INVALID_SCOPE = "invalid_scope"
    INVALID_TARGET = "invalid_target"
    INVALID_REDIRECT_URI = "invalid_redirect_uri"
    INVALID_CLIENT_METADATA = "invalid_client_metadata"
    UNSUPPORTED_GRANT_TYPE = "unsupported_grant_type"
    UNSUPPORTED_RESPONSE_TYPE = "unsupported_response_type"
    ACCESS_DENIED = "access_denied"


class OAuthError(Exception):
    """A refusal answered to the client as an RFC 6749 §5.2 body."""

    def __init__(self, error: ErrorCode, description: str) -> None:
        """Build the refusal.

        Args:
            error: Machine-readable code.
            description: A fixed sentence about the case.
        """
        super().__init__(error.value)
        self.error = error
        self.description = description

    @property
    def status(self) -> int:
        """HTTP status of the answer: 401 for an unknown client, otherwise 400."""
        return 401 if self.error is ErrorCode.INVALID_CLIENT else 400

    def body(self) -> dict[str, str]:
        """The RFC 6749 §5.2 response body."""
        return {"error": self.error.value, "error_description": self.description}


class RefreshReused(OAuthError):
    """A rotated refresh token was presented again: its whole grant has been revoked.

    The revocation is a write, so the caller must **commit** before answering.
    """

    def __init__(self, grant_id: str) -> None:
        """Build the refusal.

        Args:
            grant_id: The revoked grant (for the caller's log).
        """
        super().__init__(ErrorCode.INVALID_GRANT, "The refresh token is not valid.")
        self.grant_id = grant_id


class AuthorizeError(Exception):
    """A refused authorization request.

    ``redirect_uri`` is ``None`` until both the client and its redirect URI have been
    validated: until then the error must **not** be sent to the client (RFC 6749 §4.1.2.1).
    """

    def __init__(
        self,
        error: ErrorCode,
        description: str,
        *,
        redirect_uri: str | None = None,
        state: str | None = None,
    ) -> None:
        """Build the refusal.

        Args:
            error: Machine-readable code.
            description: A fixed sentence about the case.
            redirect_uri: The **validated** redirect URI, if there is one.
            state: The client's ``state``, passed back untouched.
        """
        super().__init__(error.value)
        self.error = error
        self.description = description
        self.redirect_uri = redirect_uri
        self.state = state
