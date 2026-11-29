"""Suno's OAuth server: discovery (RFC 8414), the authorize URL, code exchange, refresh, revoke.

Apex is a **confidential** client registered with Suno (one registration per environment, made by an
operator, never at runtime): token requests authenticate with ``client_secret_basic``, the flow uses
PKCE S256, and every token request names the resource indicator, which is what yields a token for
Suno's API.

Discovery is lazy (no network at startup) and cached for 24 hours in the process; a failure is
``suno_unavailable`` and is not cached. Logs carry the operation, the status, the duration and an
RFC 6749 error code. Never a token, a code, a verifier or the client secret, and no error carries
any of them.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Final
from urllib.parse import urlencode, urlsplit

import httpx
import msgspec
import structlog
from msgspec import Meta, Struct

from src.core.external_providers import TokenSet
from src.integrations.suno.errors import SunoInvalidGrant, SunoUnavailable

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = ["METADATA_TTL_S", "SunoOAuthClient", "TokenSet"]

logger = structlog.get_logger(__name__)

METADATA_TTL_S: Final = 24 * 60 * 60.0

# RFC 6749 §5.2 error codes: the only values of Suno's ``error`` field that are logged.
_KNOWN_ERRORS: Final = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
        "invalid_target",
    }
)

_Secret = Annotated[str, Meta(min_length=1)]


class _Metadata(Struct, frozen=True, kw_only=True):
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str
    code_challenge_methods_supported: list[str]


class _TokenAnswer(Struct, frozen=True, kw_only=True):
    access_token: _Secret
    refresh_token: _Secret
    """Required: without ``offline_access`` working, a link would die within minutes."""
    expires_in: Annotated[int, Meta(gt=0)]
    scope: str | None = None


class _TokenRefusal(Struct, frozen=True, kw_only=True):
    error: str | None = None


class SunoOAuthClient:
    """One registered client of Suno's authorization server."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        metadata_url: str,
        resource: str,
        scopes: str,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """Args:
        http: From :func:`~src.integrations.suno.transport.build_suno_http_client`.
        client_id: ``SUNO_CLIENT_ID``.
        client_secret: ``SUNO_CLIENT_SECRET``.
        redirect_uri: Exactly what was registered with Suno.
        metadata_url: The RFC 8414 discovery document.
        resource: The resource indicator (RFC 8707).
        scopes: The scopes to request, space-separated.
        monotonic: Clock of the discovery cache.
        now: Clock of token expiry.
        """
        self._http = http
        self._client_id = client_id
        self._auth = httpx.BasicAuth(client_id, client_secret)
        self._redirect_uri = redirect_uri
        self._metadata_url = metadata_url
        self._resource = resource
        self._scopes = scopes
        self._monotonic = monotonic
        self._now = now
        self._metadata: tuple[float, _Metadata] | None = None
        self._discovery_lock = asyncio.Lock()

    async def authorization_url(
        self, *, state: str, code_challenge: str, scopes: str | None = None
    ) -> str:
        """The URL the user's browser is sent to.

        Args:
            state: The flow's single-use state.
            code_challenge: The PKCE S256 challenge.
            scopes: What to ask for, space-separated; the configured scopes when ``None``.

        Raises:
            SunoUnavailable: Discovery failed.
        """
        endpoint = (await self._discover()).authorization_endpoint
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._client_id,
                "redirect_uri": self._redirect_uri,
                "scope": self._scopes if scopes is None else scopes,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "resource": self._resource,
            }
        )
        separator = "&" if urlsplit(endpoint).query else "?"
        return f"{endpoint}{separator}{query}"

    async def exchange(self, code: str, verifier: str) -> TokenSet:
        """Redeem an authorization code.

        Raises:
            SunoUnavailable: Suno refused or could not answer, or its answer lacks a refresh token
                or a lifetime.
            SunoInvalidGrant: Suno refused the code.
        """
        return await self._token(
            "exchange",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._redirect_uri,
                "code_verifier": verifier,
                "resource": self._resource,
            },
        )

    async def refresh(self, refresh_token: str) -> TokenSet:
        """Rotate the tokens. Suno issues a new refresh token each time; the old one is spent.

        Raises:
            SunoInvalidGrant: The refresh token is no longer accepted.
            SunoUnavailable: Suno could not answer, or its answer is incomplete.
        """
        return await self._token(
            "refresh",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "resource": self._resource,
            },
        )

    async def revoke(self, token: str) -> None:
        """Best effort: revoke a refresh token. Never raises."""
        started = time.monotonic()
        try:
            endpoint = (await self._discover()).revocation_endpoint
            response = await self._http.post(
                endpoint,
                data={"token": token, "token_type_hint": "refresh_token"},
                auth=self._auth,
                headers={"Accept": "application/json"},
            )
        except Exception as exc:
            logger.warning("suno.oauth", operation="revoke", status=None, error=type(exc).__name__)
            return
        self._log("revoke", response.status_code, started, None)

    # -- internals --------------------------------------------------------------------------

    async def _token(self, operation: str, form: Mapping[str, str]) -> TokenSet:
        endpoint = (await self._discover()).token_endpoint
        started = time.monotonic()
        # Taken before the request, so the stored expiry never outlives the real one.
        issued_at = self._now()
        try:
            response = await self._http.post(
                endpoint, data=dict(form), auth=self._auth, headers={"Accept": "application/json"}
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            self._log(operation, None, started, "transport")
            raise SunoUnavailable from None

        if response.status_code != httpx.codes.OK:
            try:
                refusal = msgspec.json.decode(response.content, type=_TokenRefusal)
            except msgspec.DecodeError:
                refusal = _TokenRefusal()
            error = refusal.error if refusal.error in _KNOWN_ERRORS else None
            self._log(operation, response.status_code, started, error or "refused")
            if response.status_code < 500 and error == "invalid_grant":
                raise SunoInvalidGrant
            raise SunoUnavailable

        try:
            answer = msgspec.json.decode(response.content, type=_TokenAnswer, strict=True)
            expires_at = issued_at + timedelta(seconds=answer.expires_in)
        except (msgspec.DecodeError, OverflowError):
            # ``from None``: a decode error can quote a value, and these values are tokens.
            self._log(operation, response.status_code, started, "unexpected_answer")
            raise SunoUnavailable from None
        self._log(operation, response.status_code, started, None)
        return TokenSet(
            access=answer.access_token,
            refresh=answer.refresh_token,
            expires_at=expires_at,
            scope=answer.scope,
        )

    async def _discover(self) -> _Metadata:
        async with self._discovery_lock:
            now = self._monotonic()
            if self._metadata is not None and now - self._metadata[0] < METADATA_TTL_S:
                return self._metadata[1]
            metadata = await self._fetch_metadata()
            self._metadata = (now, metadata)
            return metadata

    async def _fetch_metadata(self) -> _Metadata:
        started = time.monotonic()
        try:
            response = await self._http.get(
                self._metadata_url, headers={"Accept": "application/json"}
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            self._log("discovery", None, started, "transport")
            raise SunoUnavailable from None
        if response.status_code != httpx.codes.OK:
            self._log("discovery", response.status_code, started, "refused")
            raise SunoUnavailable
        try:
            metadata = msgspec.json.decode(response.content, type=_Metadata, strict=True)
        except msgspec.DecodeError:
            self._log("discovery", response.status_code, started, "unexpected_answer")
            raise SunoUnavailable from None
        endpoints = (
            metadata.authorization_endpoint,
            metadata.token_endpoint,
            metadata.revocation_endpoint,
        )
        # The token endpoint receives the client secret: nothing but https will do.
        if "S256" not in metadata.code_challenge_methods_supported or not all(
            urlsplit(endpoint).scheme == "https" and urlsplit(endpoint).netloc
            for endpoint in endpoints
        ):
            self._log("discovery", response.status_code, started, "unsupported")
            raise SunoUnavailable
        self._log("discovery", response.status_code, started, None)
        return metadata

    @staticmethod
    def _log(operation: str, status: int | None, started: float, error: str | None) -> None:
        log = logger.info if error is None else logger.warning
        log(
            "suno.oauth",
            operation=operation,
            status=status,
            duration_ms=round((time.monotonic() - started) * 1000),
            error=error,
        )
