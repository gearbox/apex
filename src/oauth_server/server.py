"""The authorization code flow with PKCE for public clients (OAuth 2.1), over the ports.

The server never owns a transaction: the host commits. Two calls write on a *refusal* or
need a commit to take effect, and say so in their docstrings.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.oauth_server.errors import AuthorizeError, ErrorCode, OAuthError, RefreshReused
from src.oauth_server.model import (
    AuthorizationCode,
    IssuedTokens,
    NewGrant,
    NewToken,
    PendingAuthorization,
    RefreshAttempt,
    RegisteredClient,
    Reused,
    RevocationReason,
    Rotated,
    TokenKind,
)
from src.oauth_server.pkce import is_challenge, verify_s256
from src.oauth_server.redirects import append_query, redirect_matches
from src.oauth_server.registration import parse_registration

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from src.oauth_server.model import AccessContext
    from src.oauth_server.policy import ServerPolicy
    from src.oauth_server.ports import (
        ClientStore,
        Clock,
        CodeStore,
        GrantStore,
        PendingAuthorizationStore,
        SecretFactory,
    )


def _invalid_grant() -> OAuthError:
    return OAuthError(ErrorCode.INVALID_GRANT, "The grant is not valid.")


def _required(form: Mapping[str, str], name: str) -> str:
    value = form.get(name)
    if not value:
        raise OAuthError(ErrorCode.INVALID_REQUEST, "A required parameter is missing.")
    return value


class AuthorizationServer:
    """An OAuth 2.1 authorization server for public clients."""

    def __init__(
        self,
        *,
        policy: ServerPolicy,
        clients: ClientStore,
        pending: PendingAuthorizationStore,
        codes: CodeStore,
        grants: GrantStore,
        clock: Clock,
        secrets: SecretFactory,
    ) -> None:
        """Wire the server to its host.

        Args:
            policy: Scopes, lifetimes and limits.
            clients: Registered clients.
            pending: Authorization requests awaiting a decision.
            codes: Authorization codes.
            grants: Grants and token digests.
            clock: The current time.
            secrets: Mints and hashes secrets.
        """
        self._policy = policy
        self._clients = clients
        self._pending = pending
        self._codes = codes
        self._grants = grants
        self._clock = clock
        self._secrets = secrets

    @property
    def policy(self) -> ServerPolicy:
        """The policy this server enforces."""
        return self._policy

    # -- registration ---------------------------------------------------

    async def register(self, body: bytes, *, tenant: str) -> RegisteredClient:
        """Register a public client (RFC 7591). The host commits.

        Args:
            body: The raw JSON body.
            tenant: The tenant the client registers with.

        Raises:
            OAuthError: The metadata is not acceptable.
        """
        registration = parse_registration(body, self._policy)
        client = RegisteredClient(
            client_id=self._secrets.client_id(),
            tenant=tenant,
            client_name=registration.client_name,
            client_uri=registration.client_uri,
            redirect_uris=registration.redirect_uris,
            application_type=registration.application_type,
            created_at=self._clock.now(),
            grant_types=registration.grant_types,
            response_types=registration.response_types,
        )
        await self._clients.add_client(client)
        return client

    # -- authorization --------------------------------------------------

    async def begin_authorization(
        self, params: Mapping[str, str], *, tenant: str, resource: str
    ) -> PendingAuthorization:
        """Validate an authorization request and hold it for the user's decision.

        Args:
            params: The query parameters of the request.
            tenant: The tenant addressed.
            resource: The one resource tokens may be issued for (RFC 8707).

        Returns:
            The stored pending authorization.

        Raises:
            AuthorizeError: With ``redirect_uri=None`` until the client and the redirect
                URI are both valid: such an error must not be sent to the client.
        """
        client_id = params.get("client_id")
        client = await self._clients.get_client(client_id, tenant=tenant) if client_id else None
        if client is None:
            raise AuthorizeError(ErrorCode.INVALID_CLIENT, "The client is not registered.")
        redirect_uri = params.get("redirect_uri")
        if not redirect_uri or not any(
            redirect_matches(registered, redirect_uri) for registered in client.redirect_uris
        ):
            raise AuthorizeError(
                ErrorCode.INVALID_REDIRECT_URI, "The redirect URI is not registered."
            )

        state = params.get("state")

        def refuse(error: ErrorCode, description: str) -> AuthorizeError:
            return AuthorizeError(error, description, redirect_uri=redirect_uri, state=state)

        if params.get("response_type") != "code":
            raise refuse(ErrorCode.UNSUPPORTED_RESPONSE_TYPE, "Only 'code' is supported.")
        challenge = params.get("code_challenge")
        if (
            not challenge
            or not is_challenge(challenge)
            or params.get("code_challenge_method") != "S256"
        ):
            raise refuse(ErrorCode.INVALID_REQUEST, "PKCE with S256 is required.")
        if params.get("resource") != resource:
            raise refuse(ErrorCode.INVALID_TARGET, "The resource is not served here.")
        scopes = tuple(dict.fromkeys((params.get("scope") or "").split()))
        if not set(scopes) <= set(self._policy.scopes_supported):
            raise refuse(ErrorCode.INVALID_SCOPE, "A scope is not supported.")

        pending = PendingAuthorization(
            request_id=self._secrets.request_id(),
            tenant=tenant,
            client_id=client.client_id,
            redirect_uri=redirect_uri,
            scope=" ".join(scopes) or self._policy.default_scope,
            resource=resource,
            state=state,
            code_challenge=challenge,
            expires_at=self._clock.now() + self._policy.request_ttl,
        )
        await self._pending.put(pending, ttl=self._policy.request_ttl)
        return pending

    async def describe(self, request_id: str, *, tenant: str) -> PendingAuthorization | None:
        """A pending authorization of this tenant, without spending it.

        Args:
            request_id: The id the consent page was given.
            tenant: The tenant addressed.
        """
        pending = await self._pending.get(request_id)
        if pending is None or pending.tenant != tenant or pending.expires_at <= self._clock.now():
            return None
        return pending

    async def decide(
        self,
        request_id: str,
        *,
        tenant: str,
        subject: str,
        approve: bool,
        issuer: str,
        session_issued_at: datetime,
    ) -> str | None:
        """Apply the user's decision. A request can be decided once.

        Args:
            request_id: The pending authorization.
            tenant: The tenant addressed.
            subject: The signed-in user deciding.
            approve: Whether the user grants access.
            issuer: The issuer identifier, returned as ``iss`` (RFC 9207).
            session_issued_at: When the authenticating session was issued. A code is refused
                if that session is ended before its exchange.

        Returns:
            Where to send the user's browser, or ``None`` when the request is gone or
            belongs to another tenant.
        """
        # Read first: another tenant's request must not be consumed by this call.
        if await self.describe(request_id, tenant=tenant) is None:
            return None
        pending = await self._pending.take(request_id)
        if pending is None:
            return None

        params: dict[str, str] = {}
        if approve:
            now = self._clock.now()
            code = self._secrets.authorization_code()
            await self._codes.put(
                code,
                AuthorizationCode(
                    tenant=tenant,
                    subject=subject,
                    client_id=pending.client_id,
                    redirect_uri=pending.redirect_uri,
                    scope=pending.scope,
                    resource=pending.resource,
                    code_challenge=pending.code_challenge,
                    session_issued_at=session_issued_at,
                    expires_at=now + self._policy.code_ttl,
                ),
                ttl=self._policy.code_ttl,
            )
            params["code"] = code
        else:
            params["error"] = ErrorCode.ACCESS_DENIED.value
        if pending.state is not None:
            params["state"] = pending.state
        params["iss"] = issuer
        return append_query(pending.redirect_uri, params)

    # -- tokens ---------------------------------------------------------

    async def exchange(
        self, form: Mapping[str, str], *, tenant: str, resource: str
    ) -> IssuedTokens:
        """The token endpoint: ``authorization_code`` and ``refresh_token``.

        The host commits after a successful return, and **also** after
        :class:`RefreshReused`, whose grant revocation must persist.

        Args:
            form: The form parameters.
            tenant: The tenant addressed.
            resource: The one resource tokens may be issued for.

        Raises:
            OAuthError: The request is refused.
        """
        grant_type = _required(form, "grant_type")
        if grant_type == "authorization_code":
            return await self._exchange_code(form, tenant=tenant, resource=resource)
        if grant_type == "refresh_token":
            return await self._refresh(form, tenant=tenant, resource=resource)
        raise OAuthError(ErrorCode.UNSUPPORTED_GRANT_TYPE, "The grant type is not supported.")

    async def _known_client(self, client_id: str, *, tenant: str) -> None:
        if await self._clients.get_client(client_id, tenant=tenant) is None:
            raise OAuthError(ErrorCode.INVALID_CLIENT, "The client is not registered.")

    async def _exchange_code(
        self, form: Mapping[str, str], *, tenant: str, resource: str
    ) -> IssuedTokens:
        code = _required(form, "code")
        client_id = _required(form, "client_id")
        redirect_uri = _required(form, "redirect_uri")
        verifier = _required(form, "code_verifier")
        await self._known_client(client_id, tenant=tenant)
        if form.get("resource", resource) != resource:
            raise OAuthError(ErrorCode.INVALID_TARGET, "The resource is not served here.")

        approved = await self._codes.take(code)
        now = self._clock.now()
        if (
            approved is None
            or approved.tenant != tenant
            or approved.expires_at <= now
            or approved.client_id != client_id
            or approved.redirect_uri != redirect_uri
            or approved.resource != resource
            or not verify_s256(verifier, approved.code_challenge)
        ):
            raise _invalid_grant()

        grant_id = await self._grants.create_grant(
            NewGrant(
                tenant=tenant,
                subject=approved.subject,
                client_id=client_id,
                scope=approved.scope,
                resource=resource,
                session_issued_at=approved.session_issued_at,
                created_at=now,
                refresh_expires_at=now + self._policy.refresh_ttl,
            )
        )
        if grant_id is None:
            raise _invalid_grant()
        return await self._issue(
            grant_id, tenant=tenant, client_id=client_id, scope=approved.scope, now=now
        )

    async def _refresh(
        self, form: Mapping[str, str], *, tenant: str, resource: str
    ) -> IssuedTokens:
        token = _required(form, "refresh_token")
        client_id = _required(form, "client_id")
        await self._known_client(client_id, tenant=tenant)
        if form.get("resource", resource) != resource:
            raise _invalid_grant()
        # Checked before the rotation: a refused request must not spend the token.
        if not set(form.get("scope", "").split()) <= set(self._policy.scopes_supported):
            raise OAuthError(ErrorCode.INVALID_SCOPE, "A scope is not supported.")

        now = self._clock.now()
        outcome = await self._grants.rotate_refresh(
            RefreshAttempt(
                tenant=tenant,
                token_hash=self._secrets.digest(token),
                client_id=client_id,
                resource=resource,
                now=now,
                refresh_expires_at=now + self._policy.refresh_ttl,
            )
        )
        match outcome:
            case Rotated(grant_id=grant_id, scope=scope):
                return await self._issue(
                    grant_id, tenant=tenant, client_id=client_id, scope=scope, now=now
                )
            case Reused(grant_id=grant_id):
                await self._grants.revoke_grant(
                    grant_id, tenant=tenant, reason=RevocationReason.REFRESH_REUSE, now=now
                )
                raise RefreshReused(grant_id)
            case None:
                raise _invalid_grant()

    async def _issue(
        self, grant_id: str, *, tenant: str, client_id: str, scope: str, now: datetime
    ) -> IssuedTokens:
        access = self._secrets.access_token()
        refresh = self._secrets.refresh_token()
        for kind, secret, ttl in (
            (TokenKind.ACCESS, access, self._policy.access_ttl),
            (TokenKind.REFRESH, refresh, self._policy.refresh_ttl),
        ):
            await self._grants.add_token(
                NewToken(
                    tenant=tenant,
                    grant_id=grant_id,
                    kind=kind,
                    token_hash=self._secrets.digest(secret),
                    created_at=now,
                    expires_at=now + ttl,
                )
            )
        return IssuedTokens(
            access_token=access,
            refresh_token=refresh,
            expires_in=int(self._policy.access_ttl.total_seconds()),
            scope=scope,
            grant_id=grant_id,
            client_id=client_id,
        )

    # -- revocation and verification ------------------------------------

    async def revoke(self, form: Mapping[str, str], *, tenant: str) -> None:
        """RFC 7009. Never says whether the token existed. The host commits.

        Either kind of token revokes its whole grant (§2.1 allows it for an access token).

        Args:
            form: The form parameters: ``token`` and optionally ``client_id``.
            tenant: The tenant addressed.

        Raises:
            OAuthError: ``token`` is missing.
        """
        token = _required(form, "token")
        stored = await self._grants.find_token(self._secrets.digest(token), tenant=tenant)
        if stored is None or form.get("client_id", stored.client_id) != stored.client_id:
            return
        await self._grants.revoke_grant(
            stored.grant_id,
            tenant=tenant,
            reason=RevocationReason.CLIENT_REVOKED,
            now=self._clock.now(),
        )

    async def authenticate(
        self, access_token: str, *, tenant: str, resource: str
    ) -> AccessContext | None:
        """Who an access token acts for on this resource.

        Args:
            access_token: The bearer token.
            tenant: The tenant addressed.
            resource: The resource being accessed.

        Returns:
            ``None`` for an unknown, expired or revoked token, a refresh token, or a token
            of another tenant or resource.
        """
        context = await self._grants.verify_access(
            self._secrets.digest(access_token), tenant=tenant, now=self._clock.now()
        )
        if context is None or context.resource != resource:
            return None
        return context
