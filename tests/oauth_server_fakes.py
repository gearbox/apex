"""In-memory implementations of the authorization server's ports, for unit tests.

``MemoryGrants`` follows the rules the Postgres repository implements; the repository's own
behaviour (locks, the conditional update) is proven in the integration tests.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from src.oauth_server import (
    AccessContext,
    AuthorizationCode,
    AuthorizationServer,
    IssuedTokens,
    NewGrant,
    NewToken,
    PendingAuthorization,
    RefreshAttempt,
    RefreshRotation,
    RegisteredClient,
    Reused,
    RevocationReason,
    Rotated,
    ServerPolicy,
    StoredToken,
    TokenKind,
)

TENANT: Final = "synthara"
OTHER_TENANT: Final = "vex"
ISSUER: Final = "https://api.synthara.test"
RESOURCE: Final = f"{ISSUER}/mcp"
CLAUDE_CALLBACK: Final = "https://claude.ai/api/mcp/auth_callback"
VERIFIER: Final = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
CHALLENGE: Final = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
STATE: Final = "state-7f3a-SECRET"
SUBJECT: Final = "user-1"

POLICY: Final = ServerPolicy(
    scopes_supported=("studio:read",),
    default_scope="studio:read",
    access_ttl=timedelta(hours=1),
    refresh_ttl=timedelta(days=30),
    code_ttl=timedelta(seconds=60),
    request_ttl=timedelta(minutes=10),
    resource_name="Synthara",
)


class FakeClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> None:
        self.current += delta


class FakeSecrets:
    """Predictable but distinct values with the real prefixes."""

    def __init__(self) -> None:
        self._count = 0

    def _next(self, prefix: str) -> str:
        self._count += 1
        return f"{prefix}{self._count:04d}" + "x" * 32

    def client_id(self) -> str:
        return self._next("mcpc_")

    def request_id(self) -> str:
        return self._next("req_")

    def authorization_code(self) -> str:
        return self._next("mcp_ac_")

    def access_token(self) -> str:
        return self._next("mcp_at_")

    def refresh_token(self) -> str:
        return self._next("mcp_rt_")

    def digest(self, secret: str) -> str:
        return hashlib.sha256(secret.encode()).hexdigest()


class MemoryClients:
    def __init__(self) -> None:
        self.by_id: dict[str, RegisteredClient] = {}

    async def add_client(self, client: RegisteredClient) -> None:
        self.by_id[client.client_id] = client

    async def get_client(self, client_id: str, *, tenant: str) -> RegisteredClient | None:
        client = self.by_id.get(client_id)
        return client if client is not None and client.tenant == tenant else None


class MemoryPending:
    def __init__(self) -> None:
        self.by_id: dict[str, PendingAuthorization] = {}

    async def put(self, pending: PendingAuthorization, *, ttl: timedelta) -> None:  # noqa: ARG002
        self.by_id[pending.request_id] = pending

    async def get(self, request_id: str) -> PendingAuthorization | None:
        return self.by_id.get(request_id)

    async def take(self, request_id: str) -> PendingAuthorization | None:
        return self.by_id.pop(request_id, None)


class MemoryCodes:
    def __init__(self) -> None:
        self.by_code: dict[str, AuthorizationCode] = {}

    async def put(self, code: str, approved: AuthorizationCode, *, ttl: timedelta) -> None:  # noqa: ARG002
        self.by_code[code] = approved

    async def take(self, code: str) -> AuthorizationCode | None:
        return self.by_code.pop(code, None)


@dataclass
class StoredGrant:
    new: NewGrant
    refresh_expires_at: datetime
    revoked_reason: str | None = None


@dataclass
class StoredRow:
    new: NewToken
    rotated_at: datetime | None = None


@dataclass
class MemoryGrants:
    grants: dict[str, StoredGrant] = field(default_factory=dict)
    tokens: dict[str, StoredRow] = field(default_factory=dict)
    refused_subjects: set[str] = field(default_factory=set)

    async def create_grant(self, grant: NewGrant) -> str | None:
        if grant.subject in self.refused_subjects:
            return None
        for stored in self.grants.values():
            if (
                stored.revoked_reason is None
                and stored.new.subject == grant.subject
                and stored.new.client_id == grant.client_id
            ):
                stored.revoked_reason = "superseded"
        grant_id = str(UUID(int=len(self.grants) + 1))  # the real ids are UUIDs
        self.grants[grant_id] = StoredGrant(grant, grant.refresh_expires_at)
        return grant_id

    async def add_token(self, token: NewToken) -> None:
        self.tokens[token.token_hash] = StoredRow(token)

    async def rotate_refresh(self, attempt: RefreshAttempt) -> RefreshRotation:
        row = self.tokens.get(attempt.token_hash)
        if row is None or row.new.kind is not TokenKind.REFRESH or row.new.tenant != attempt.tenant:
            return None
        grant = self.grants[row.new.grant_id]
        if grant.revoked_reason is not None:
            return None
        if row.rotated_at is not None:
            return Reused(grant_id=row.new.grant_id)
        if (
            row.new.expires_at <= attempt.now
            or grant.new.client_id != attempt.client_id
            or grant.new.resource != attempt.resource
        ):
            return None
        row.rotated_at = attempt.now
        grant.refresh_expires_at = attempt.refresh_expires_at
        return Rotated(grant_id=row.new.grant_id, scope=grant.new.scope)

    async def find_token(self, token_hash: str, *, tenant: str) -> StoredToken | None:
        row = self.tokens.get(token_hash)
        if row is None or row.new.tenant != tenant:
            return None
        return StoredToken(
            grant_id=row.new.grant_id, client_id=self.grants[row.new.grant_id].new.client_id
        )

    async def revoke_grant(
        self,
        grant_id: str,
        *,
        tenant: str,
        reason: RevocationReason,
        now: datetime,  # noqa: ARG002
    ) -> None:
        grant = self.grants[grant_id]
        if grant.new.tenant == tenant and grant.revoked_reason is None:
            grant.revoked_reason = reason.value

    async def verify_access(
        self, token_hash: str, *, tenant: str, now: datetime
    ) -> AccessContext | None:
        row = self.tokens.get(token_hash)
        if (
            row is None
            or row.new.kind is not TokenKind.ACCESS
            or row.new.tenant != tenant
            or row.new.expires_at <= now
        ):
            return None
        grant = self.grants[row.new.grant_id]
        if grant.revoked_reason is not None:
            return None
        return AccessContext(
            tenant=tenant,
            subject=grant.new.subject,
            client_id=grant.new.client_id,
            grant_id=row.new.grant_id,
            scope=grant.new.scope,
            resource=grant.new.resource,
        )


@dataclass
class Harness:
    server: AuthorizationServer
    clients: MemoryClients
    pending: MemoryPending
    codes: MemoryCodes
    grants: MemoryGrants
    clock: FakeClock

    async def register(
        self, *redirect_uris: str, tenant: str = TENANT, name: str = "Claude"
    ) -> RegisteredClient:
        uris = ", ".join(f'"{uri}"' for uri in redirect_uris or (CLAUDE_CALLBACK,))
        body = f'{{"client_name": "{name}", "redirect_uris": [{uris}]}}'.encode()
        return await self.server.register(body, tenant=tenant)

    @staticmethod
    def authorize_params(client_id: str, /, **changes: str | None) -> dict[str, str]:
        params: dict[str, str | None] = {
            "client_id": client_id,
            "redirect_uri": CLAUDE_CALLBACK,
            "response_type": "code",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            "state": STATE,
            **changes,
        }
        return {name: value for name, value in params.items() if value is not None}

    async def approve(
        self,
        client_id: str,
        *,
        subject: str = SUBJECT,
        redirect_uri: str = CLAUDE_CALLBACK,
        session_issued_at: datetime | None = None,
    ) -> str:
        """Authorize and approve; returns the authorization code."""
        pending = await self.server.begin_authorization(
            self.authorize_params(client_id, redirect_uri=redirect_uri),
            tenant=TENANT,
            resource=RESOURCE,
        )
        url = await self.server.decide(
            pending.request_id,
            tenant=TENANT,
            subject=subject,
            approve=True,
            issuer=ISSUER,
            session_issued_at=session_issued_at or self.clock.now(),
        )
        assert url is not None
        return query_of(url)["code"]

    @staticmethod
    def code_form(client_id: str, code: str, /, **changes: str | None) -> dict[str, str]:
        form: dict[str, str | None] = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": CLAUDE_CALLBACK,
            "code_verifier": VERIFIER,
            "resource": RESOURCE,
            **changes,
        }
        return {name: value for name, value in form.items() if value is not None}

    @staticmethod
    def refresh_form(client_id: str, token: str, /, **changes: str | None) -> dict[str, str]:
        form: dict[str, str | None] = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": token,
            "resource": RESOURCE,
            **changes,
        }
        return {name: value for name, value in form.items() if value is not None}

    async def exchange(self, form: dict[str, str], *, tenant: str = TENANT) -> IssuedTokens:
        return await self.server.exchange(form, tenant=tenant, resource=RESOURCE)

    async def connect(self, *, subject: str = SUBJECT) -> tuple[RegisteredClient, IssuedTokens]:
        """The whole flow: a registered client holding tokens."""
        client = await self.register()
        code = await self.approve(client.client_id, subject=subject)
        return client, await self.exchange(self.code_form(client.client_id, code))


def make_harness() -> Harness:
    clients, pending, codes, grants, clock = (
        MemoryClients(),
        MemoryPending(),
        MemoryCodes(),
        MemoryGrants(),
        FakeClock(),
    )
    server = AuthorizationServer(
        policy=POLICY,
        clients=clients,
        pending=pending,
        codes=codes,
        grants=grants,
        clock=clock,
        secrets=FakeSecrets(),
    )
    return Harness(server, clients, pending, codes, grants, clock)


def query_of(url: str) -> dict[str, str]:
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}
