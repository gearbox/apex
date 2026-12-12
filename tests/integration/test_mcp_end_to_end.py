"""MCP end to end: the real app over real PostgreSQL, from the first 401 to a tool call.

The app runs in the test's event loop (``httpx.ASGITransport``), so it shares ``db_session``.
Only the request session, the settings, the JWT keys, the legal documents, the rate limiter's
storage and the Redis behind pending requests and codes are the test's own.
"""

from __future__ import annotations

import importlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import httpx2
import pytest
import pytest_asyncio
from limits.aio.storage import MemoryStorage
from litestar.di import Provide
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: TC002 - Litestar reads the provider's hints

from src.api.dependencies.common import dependencies
from src.api.dependencies.mcp import McpTokenVerifier
from src.api.schemas.studio import ArtistCreate
from src.api.security.jwt import JWTConfig, JWTService
from src.api.security.mcp import MCP_VERIFIER_STATE_KEY
from src.core.config import Settings
from src.core.enums import Product
from src.core.product_registry import PRODUCT_REGISTRY, SYNTHARA_CONFIG, VEX_CONFIG
from tests.legal_support import make_legal_registry
from tests.mcp_support import ISSUER, RESOURCE, FakeStoreRedis, no_revocation
from tests.oauth_server_fakes import CHALLENGE, CLAUDE_CALLBACK, VERIFIER
from tests.studio_world import StudioWorld

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

    from src.db.models.user import User

APP_URL: Final = "https://app.synthara.app"
VEX_ISSUER: Final = "https://api.vex.pics"
STATE: Final = "client-state-91"
PRM_URL: Final = f"{ISSUER}/.well-known/oauth-protected-resource/mcp"
CHALLENGE_HEADER: Final = f'Bearer resource_metadata="{PRM_URL}", scope="studio:read"'
_JWT_SECRET: Final = "integration-mcp-secret-key-32-bytes-long"


@dataclass
class Apex:
    """A built app and what a test needs to drive it."""

    app: Any
    jwt: JWTService
    store: FakeStoreRedis

    @asynccontextmanager
    async def http(self, base_url: str = ISSUER) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url=base_url,
        ) as client:
            yield client

    def signed_in(self, user: User) -> dict[str, str]:
        """The headers of this user's browser session."""
        token, _ = self.jwt.create_access_token(user.id, product_id=user.product_id)
        return {"Authorization": f"Bearer {token}"}


BuildApex = "Callable[..., Apex]"


@pytest.fixture
def build_apex(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Apex]:
    """Build the real app with MCP settings; keyword arguments override them."""

    def build(**overrides: Any) -> Apex:
        settings = Settings(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            **{
                "mcp_enabled": True,
                "api_public_url_vex": VEX_ISSUER,
                "api_public_url_synthara": ISSUER,
                "app_url_synthara": APP_URL,
                "redis_url": "redis://unused:6379/0",
                **overrides,
            },
        )
        store = FakeStoreRedis()
        revocation = no_revocation()

        async def provide_session() -> AsyncGenerator[AsyncSession]:
            # What get_db_session does: commit on success, roll back on failure.
            try:
                yield db_session
            except Exception:
                await db_session.rollback()
                raise
            await db_session.commit()

        @asynccontextmanager
        async def session_scope() -> AsyncIterator[AsyncSession]:
            yield db_session

        module = importlib.import_module("src.api.app")
        monkeypatch.setattr(module, "configure_logging", lambda _settings: None)
        monkeypatch.setattr(module, "get_settings", lambda: settings)
        monkeypatch.setattr(
            module,
            "dependencies",
            {
                **dependencies,
                "session": Provide(provide_session),
                "settings": Provide(lambda: settings, sync_to_thread=False),
                "token_revocation_service": Provide(lambda: revocation, sync_to_thread=False),
            },
        )
        monkeypatch.setattr("src.api.middleware.rate_limit._limiter_storage", MemoryStorage())
        monkeypatch.setattr("src.api.dependencies.mcp.get_operational_redis_client", lambda: store)

        app = module.create_app()
        jwt = JWTService(JWTConfig(secret_key=_JWT_SECRET))
        app.state["jwt_service"] = jwt
        app.state["token_revocation"] = revocation
        app.state["legal_registry"] = make_legal_registry()
        app.state[MCP_VERIFIER_STATE_KEY] = McpTokenVerifier(
            settings=settings, revocation=revocation, session_scope=session_scope
        )
        return Apex(app=app, jwt=jwt, store=store)

    return build


async def _studio(
    session: AsyncSession,
    user: User,
    make_library_project: Any,
    *,
    artists: int,
    tracks: int,
) -> None:
    """One studio project with this many tracks, and this many artists."""
    project = await make_library_project(user=user, product_id=user.product_id)
    world = StudioWorld(
        session=session, user=user, library_project=project, product_id=user.product_id
    )
    await world.enable()
    for number in range(tracks):
        await world.new_track(f"Track {number}")
    for _ in range(artists):
        await world.artists.create(
            user.id, user.product_id, ArtistCreate(name=f"Nova {uuid4().hex}")
        )


async def _register(http: httpx.AsyncClient, name: str = "Claude") -> str:
    response = await http.post(
        "/oauth/register", json={"client_name": name, "redirect_uris": [CLAUDE_CALLBACK]}
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    client_id: str = response.json()["client_id"]
    return client_id


def _authorize_params(client_id: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLAUDE_CALLBACK,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
        "scope": "studio:read",
        "state": STATE,
    }


def _query(url: str) -> dict[str, str]:
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}


async def _ask(http: httpx.AsyncClient, client_id: str) -> str:
    """Start an authorization; returns the pending request's id."""
    response = await http.get("/oauth/authorize", params=_authorize_params(client_id))
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(f"{APP_URL}/connect/authorize?request=")
    return _query(location)["request"]


async def _decide(
    http: httpx.AsyncClient, request_id: str, headers: dict[str, str], decision: str
) -> httpx.Response:
    return await http.post(
        f"/v1/mcp/authorization-requests/{request_id}/decision",
        json={"decision": decision},
        headers=headers,
    )


async def _connect(apex: Apex, http: httpx.AsyncClient, user: User) -> tuple[str, dict[str, Any]]:
    """Register, ask, approve and exchange; returns the client id and the token answer."""
    client_id = await _register(http)
    request_id = await _ask(http, client_id)
    decided = await _decide(http, request_id, apex.signed_in(user), "approve")
    assert decided.status_code == 200, decided.text
    answer = _query(decided.json()["redirect_to"])
    assert (answer["state"], answer["iss"]) == (STATE, ISSUER)
    response = await http.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": answer["code"],
            "redirect_uri": CLAUDE_CALLBACK,
            "code_verifier": VERIFIER,
            "resource": RESOURCE,
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    return client_id, response.json()


@pytest_asyncio.fixture
async def synthara_user(make_user: Any) -> User:
    user: User = await make_user(
        email=f"mcp-{uuid4().hex[:12]}@example.com", display_name="Nova", product_id="synthara"
    )
    return user


# -- the whole flow ----------------------------------------------------------


async def test_a_client_connects_and_calls_get_account(
    build_apex: Callable[..., Apex],
    db_session: AsyncSession,
    synthara_user: User,
    make_user: Any,
    make_library_project: Any,
) -> None:
    await _studio(db_session, synthara_user, make_library_project, artists=1, tracks=2)
    # The same person on vex is another account: none of it may be counted.
    vex_user = await make_user(email=synthara_user.email, product_id="vex")
    await _studio(db_session, vex_user, make_library_project, artists=2, tracks=3)
    await db_session.commit()
    apex = build_apex()

    async with apex.http() as http:
        # Discovery, as a client does it: the 401 names the metadata, which names the server.
        probe = await http.post("/mcp", json={})
        assert probe.status_code == 401
        assert probe.headers["www-authenticate"] == CHALLENGE_HEADER
        resource = (await http.get(PRM_URL)).json()
        assert resource == {
            "resource": RESOURCE,
            "authorization_servers": [ISSUER],
            "scopes_supported": ["studio:read"],
            "bearer_methods_supported": ["header"],
            "resource_name": "Synthara",
        }
        server = (await http.get(f"{ISSUER}/.well-known/oauth-authorization-server")).json()
        assert server["issuer"] == ISSUER
        assert server["registration_endpoint"] == f"{ISSUER}/oauth/register"
        assert server["code_challenge_methods_supported"] == ["S256"]

        _, tokens = await _connect(apex, http, synthara_user)

    assert tokens["token_type"] == "Bearer"
    assert tokens["scope"] == "studio:read"
    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=apex.app),
            base_url=ISSUER,
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        ) as transport,
        Client(streamable_http_client(RESOURCE, http_client=transport)) as client,
    ):
        assert client.protocol_version == "2026-07-28"
        listed = await client.list_tools()
        (tool,) = listed.tools
        result = await client.call_tool("get_account", {})

    assert tool.name == "get_account"
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True
    assert tool.output_schema is not None
    assert {"display_name", "product_id", "artists", "projects", "tracks"} <= set(
        tool.output_schema["properties"]
    )
    assert not result.is_error, result.content
    assert result.structured_content == {
        "display_name": "Nova",
        "product_id": "synthara",
        "artists": 1,
        "projects": 1,
        "tracks": 2,
    }


async def test_the_tool_route_cannot_be_called_over_http(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    apex = build_apex()

    async with apex.http() as http:
        response = await http.get("/_mcp/account", headers=apex.signed_in(synthara_user))

    assert response.status_code == 403, response.text


# -- the challenge -----------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_the_unauthenticated_probe_gets_the_challenge_whatever_its_version(
    build_apex: Callable[..., Apex], method: str
) -> None:
    async with build_apex().http() as http:
        response = await http.request(
            method, "/mcp", headers={"MCP-Protocol-Version": "2025-11-25"}
        )

    assert response.status_code == 401, response.text
    assert response.headers["www-authenticate"] == CHALLENGE_HEADER


@pytest.mark.parametrize(
    "authorization", ["Bearer mcp_at_unknown", "Basic dXNlcjpwdw==", "Bearer "]
)
async def test_a_bad_token_is_named_in_the_challenge(
    build_apex: Callable[..., Apex], authorization: str
) -> None:
    async with build_apex().http() as http:
        response = await http.post("/mcp", json={}, headers={"Authorization": authorization})

    expected = CHALLENGE_HEADER
    if authorization == "Bearer mcp_at_unknown":
        expected += ', error="invalid_token"'
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == expected


async def test_a_revoked_or_refresh_token_does_not_open_mcp(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    apex = build_apex()

    async with apex.http() as http:
        client_id, tokens = await _connect(apex, http, synthara_user)
        with_refresh = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['refresh_token']}"}
        )
        revoked = await http.post(
            "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": client_id}
        )
        after = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )

    assert with_refresh.status_code == 401
    assert (revoked.status_code, revoked.content) == (200, b"")
    assert after.status_code == 401
    assert after.headers["www-authenticate"].endswith('error="invalid_token"')


# -- OAuth answers -----------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "kwargs", "status", "error"),
    [
        ("/oauth/token", {"data": {"grant_type": "password"}}, 400, "unsupported_grant_type"),
        (
            "/oauth/token",
            {"data": {"grant_type": "refresh_token", "client_id": "x", "refresh_token": "y"}},
            401,
            "invalid_client",
        ),
        ("/oauth/token", {"json": {"grant_type": "refresh_token"}}, 400, "invalid_request"),
        (
            "/oauth/token",
            {
                "content": b"grant_type=refresh_token&client_id=a%00&refresh_token=y",
                "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            },
            400,
            "invalid_request",
        ),
        (
            "/oauth/token",
            {
                "content": b"grant_type=refresh_token&grant_type=authorization_code",
                "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            },
            400,
            "invalid_request",
        ),
        ("/oauth/revoke", {"data": {"client_id": "x"}}, 400, "invalid_request"),
        (
            "/oauth/register",
            {
                "json": {
                    "redirect_uris": [CLAUDE_CALLBACK],
                    "token_endpoint_auth_method": "client_secret_post",
                }
            },
            400,
            "invalid_client_metadata",
        ),
        (
            "/oauth/register",
            {"json": {"redirect_uris": ["http://evil.example/cb"]}},
            400,
            "invalid_redirect_uri",
        ),
    ],
)
async def test_oauth_refusals_have_the_rfc_shape(
    build_apex: Callable[..., Apex],
    path: str,
    kwargs: dict[str, Any],
    status: int,
    error: str,
) -> None:
    async with build_apex().http() as http:
        response = await http.post(path, **kwargs)

    assert response.status_code == status, response.text
    assert set(response.json()) == {"error", "error_description"}
    assert response.json()["error"] == error
    assert response.headers["cache-control"] == "no-store"


async def test_authorize_never_sends_an_error_to_an_unchecked_uri(
    build_apex: Callable[..., Apex],
) -> None:
    async with build_apex().http() as http:
        client_id = await _register(http)
        unknown = await http.get("/oauth/authorize", params=_authorize_params("mcpc_nobody"))
        foreign_uri = await http.get(
            "/oauth/authorize",
            params={**_authorize_params(client_id), "redirect_uri": "https://evil.example/cb"},
        )
        repeated = await http.get(f"/oauth/authorize?client_id={client_id}&client_id={client_id}")
        bad_scope = await http.get(
            "/oauth/authorize", params={**_authorize_params(client_id), "scope": "admin"}
        )

    consent = f"{APP_URL}/connect/authorize?error="
    assert unknown.headers["location"] == f"{consent}invalid_client"
    assert foreign_uri.headers["location"] == f"{consent}invalid_redirect_uri"
    assert repeated.headers["location"] == f"{consent}invalid_request"
    assert bad_scope.headers["location"].startswith(f"{CLAUDE_CALLBACK}?")
    assert _query(bad_scope.headers["location"]) == {
        "error": "invalid_scope",
        "state": STATE,
        "iss": ISSUER,
    }


# -- consent and connections -------------------------------------------------


async def test_a_request_is_described_and_decided_once(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    apex = build_apex()
    headers = apex.signed_in(synthara_user)

    async with apex.http() as http:
        client_id = await _register(http, "Claude")
        request_id = await _ask(http, client_id)
        url = f"/v1/mcp/authorization-requests/{request_id}"
        anonymous = await http.get(url)
        described = await http.get(url, headers=headers)
        malformed = await _decide(http, request_id, headers, "maybe")
        denied = await _decide(http, request_id, headers, "deny")
        again = await _decide(http, request_id, headers, "approve")
        gone = await http.get(url, headers=headers)

    assert anonymous.status_code == 401
    assert (malformed.status_code, malformed.json()["error"]) == (400, "bad_request")
    body = described.json()
    assert body["client"] == {
        "name": "Claude",
        "verified": True,
        "verified_name": "Claude",
        "redirect": {"kind": "web", "host": "claude.ai"},
    }
    assert body["scopes"] == ["studio:read"]
    assert denied.status_code == 200, denied.text
    location = denied.json()["redirect_to"]
    assert location.startswith(f"{CLAUDE_CALLBACK}?")
    assert _query(location) == {"error": "access_denied", "state": STATE, "iss": ISSUER}
    for response in (again, gone):
        assert response.status_code == 404
        assert response.json()["error"] == "mcp_request_not_found"


async def test_connections_are_the_owners_to_see_and_to_end(
    build_apex: Callable[..., Apex],
    synthara_user: User,
    make_user: Any,
    db_session: AsyncSession,
) -> None:
    other = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="synthara")
    await db_session.commit()
    apex = build_apex()
    # Built up front: a refused request rolls the shared session back, expiring the users.
    owner, stranger = apex.signed_in(synthara_user), apex.signed_in(other)

    async with apex.http() as http:
        _, tokens = await _connect(apex, http, synthara_user)
        mine = (await http.get("/v1/mcp/connections", headers=owner)).json()
        theirs = (await http.get("/v1/mcp/connections", headers=stranger)).json()
        url = f"/v1/mcp/connections/{mine[0]['grant_id']}"
        foreign = await http.delete(url, headers=stranger)
        still = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        ended = await http.delete(url, headers=owner)
        repeated = await http.delete(url, headers=owner)
        after = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        left = (await http.get("/v1/mcp/connections", headers=owner)).json()

    assert theirs == []
    (connection,) = mine
    assert connection["client"]["verified_name"] == "Claude"
    assert connection["scopes"] == ["studio:read"]
    assert connection["connected_at"] == connection["last_used_at"]
    assert foreign.status_code == 404
    assert foreign.json()["error"] == "mcp_connection_not_found"
    assert still.status_code != 401
    assert ended.status_code == 204
    assert repeated.status_code == 404
    assert after.status_code == 401
    assert left == []


async def test_the_decision_is_behind_the_legal_gate(
    build_apex: Callable[..., Apex], make_user: Any, db_session: AsyncSession
) -> None:
    user = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="vex")
    await db_session.commit()
    apex = build_apex()
    registry = make_legal_registry()
    assert registry.required_digest(VEX_CONFIG, today=datetime.now(UTC).date()) is not None

    async with apex.http(VEX_ISSUER) as http:
        response = await _decide(http, "any", apex.signed_in(user), "approve")

    assert response.status_code == 428, response.text
    assert response.json()["error"] == "legal_acceptance_required"


# -- not served ----------------------------------------------------------------


_SURFACE: Final = [
    ("GET", "/mcp"),
    ("POST", "/mcp"),
    ("GET", "/.well-known/oauth-protected-resource/mcp"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("POST", "/oauth/register"),
    ("GET", "/oauth/authorize"),
    ("POST", "/oauth/token"),
    ("POST", "/oauth/revoke"),
    ("GET", "/v1/mcp/authorization-requests/abc"),
    ("POST", "/v1/mcp/authorization-requests/abc/decision"),
    ("GET", "/v1/mcp/connections"),
    ("DELETE", "/v1/mcp/connections/00000000-0000-0000-0000-000000000000"),
]


@pytest.mark.parametrize(
    ("case", "base_url"),
    [
        ("mcp_off", ISSUER),
        ("product_without_mcp", ISSUER),
        ("another_host_of_the_product", "https://synthara.app"),
        ("a_host_of_no_product", "https://evil.example"),
    ],
)
async def test_nothing_of_mcp_exists_where_it_is_not_served(
    build_apex: Callable[..., Apex],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    base_url: str,
) -> None:
    if case == "product_without_mcp":
        without = replace(SYNTHARA_CONFIG, features=SYNTHARA_CONFIG.features - {"mcp"})
        registry = {**PRODUCT_REGISTRY, Product.SYNTHARA: without}
        monkeypatch.setattr("src.api.security.mcp.PRODUCT_REGISTRY", registry)
    overrides: dict[str, Any] = {"mcp_enabled": False} if case == "mcp_off" else {}
    apex = build_apex(**overrides)

    async with apex.http(base_url) as http:
        answers = {
            f"{method} {path}": (await http.request(method, path)).status_code
            for method, path in _SURFACE
        }

    assert answers == dict.fromkeys(answers, 404)
