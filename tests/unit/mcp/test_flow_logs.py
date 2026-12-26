"""One whole OAuth and MCP flow through the real app, watching what reaches the logs.

The app is ``create_app`` with every route, guard and middleware; only the authorization
server's storage, the database session and the tool's read side are in memory.
"""

from __future__ import annotations

import importlib
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from limits.aio.storage import MemoryStorage
from litestar.di import Provide
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from src.api.dependencies.common import dependencies
from src.api.schemas.mcp import AccountSummary
from src.api.security.jwt import JWTConfig, JWTService
from src.api.security.mcp import MCP_VERIFIER_STATE_KEY
from src.api.services.mcp.catalog import StudioCatalogService
from src.api.services.mcp.consent import McpConsentService
from src.api.services.token_revocation import TokenRevocationService
from src.core.config import Settings
from src.core.product_registry import SYNTHARA_CONFIG
from tests.legal_support import make_legal_registry
from tests.oauth_server_fakes import (
    CHALLENGE,
    CLAUDE_CALLBACK,
    VERIFIER,
    make_harness,
    query_of,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from tests.oauth_server_fakes import Harness

pytestmark = pytest.mark.unit

_ISSUER = "https://api.synthara.app"
_STATE = "state-7f3a-SECRET"
_SERVER_LOGGERS = ("src", "litestar", "litestar_mcp")


class _Verifier:
    def __init__(self, harness: Harness) -> None:
        self._harness = harness

    async def authenticate(self, token: str, *, tenant: str, resource: str) -> Any:
        return await self._harness.server.authenticate(token, tenant=tenant, resource=resource)


class _Catalog(StudioCatalogService):
    def __init__(self) -> None:
        pass

    async def account_summary(self, principal: Any) -> AccountSummary:
        return AccountSummary(
            display_name="Nova", product_id=principal.product_id, artists=1, projects=2, tracks=3
        )


def _app(monkeypatch: pytest.MonkeyPatch, harness: Harness) -> Any:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        mcp_enabled=True,
        api_public_url_vex="https://api.vex.pics",
        api_public_url_synthara=_ISSUER,
        redis_url="redis://unused:6379/0",
    )
    clients = harness.clients

    def consent() -> McpConsentService:
        repository = AsyncMock()
        repository.get_client = clients.get_client
        return McpConsentService(server=harness.server, repository=repository, clock=harness.clock)

    revocation = TokenRevocationService(None, max_token_ttl_seconds=0)

    async def session() -> AsyncGenerator[Any]:
        yield AsyncMock(spec=AsyncSession)

    module = importlib.import_module("src.api.app")
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        "src.api.middleware.product.resolve_product_by_domain",
        lambda hostname: SYNTHARA_CONFIG if hostname == "api.synthara.app" else None,
    )
    monkeypatch.setattr(
        module,
        "dependencies",
        {
            **dependencies,
            "settings": Provide(lambda: settings, sync_to_thread=False),
            "session": Provide(session),
            "mcp_authorization_server": Provide(lambda: harness.server, sync_to_thread=False),
            "mcp_consent_service": Provide(consent, sync_to_thread=False),
            "token_revocation_service": Provide(lambda: revocation, sync_to_thread=False),
            "studio_catalog_service": Provide(_Catalog, sync_to_thread=False),
        },
    )
    monkeypatch.setattr("src.api.middleware.rate_limit._limiter_storage", MemoryStorage())
    app = module.create_app()
    app.state[MCP_VERIFIER_STATE_KEY] = _Verifier(harness)
    app.state["token_revocation"] = revocation
    return app


def _mcp_request(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {**(params or {}), "_meta": meta},
    }


async def test_no_secret_of_a_whole_flow_reaches_a_log(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    harness = make_harness()
    harness.clock.current = datetime.now(UTC)
    app = _app(monkeypatch, harness)
    user_id = uuid4()
    jwt = JWTService(JWTConfig(secret_key="unit-mcp-flow-secret-key-32-bytes-long"))
    app.state["jwt_service"] = jwt
    app.state["token_revocation"] = TokenRevocationService(None, max_token_ttl_seconds=0)
    legal = make_legal_registry()
    app.state["legal_registry"] = legal
    session_token, _ = jwt.create_access_token(
        user_id,
        product_id="synthara",
        legal_digest=legal.required_digest(SYNTHARA_CONFIG, today=datetime.now(UTC).date()),
    )
    signed_in = {"Authorization": f"Bearer {session_token}"}
    caplog.set_level(logging.DEBUG)

    with capture_logs() as logs:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_ISSUER
        ) as http:
            registered = await http.post(
                "/oauth/register", json={"redirect_uris": [CLAUDE_CALLBACK]}
            )
            assert registered.status_code == 201, registered.text
            client_id = registered.json()["client_id"]
            authorize = await http.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": CLAUDE_CALLBACK,
                    "code_challenge": CHALLENGE,
                    "code_challenge_method": "S256",
                    "resource": f"{_ISSUER}/mcp",
                    "state": _STATE,
                },
            )
            request_id = query_of(authorize.headers["location"])["request"]
            # A refused request that goes back to the client, state and all.
            refused = await http.get(
                "/oauth/authorize",
                params={
                    "client_id": client_id,
                    "redirect_uri": CLAUDE_CALLBACK,
                    "state": _STATE,
                },
            )
            decision = await http.post(
                f"/v1/mcp/authorization-requests/{request_id}/decision",
                json={"decision": "approve"},
                headers=signed_in,
            )
            assert decision.status_code == 200, decision.text
            code = query_of(decision.json()["redirect_to"])["code"]
            exchange = {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": CLAUDE_CALLBACK,
                "code_verifier": VERIFIER,
            }
            tokens = (await http.post("/oauth/token", data=exchange)).json()
            replayed_code = await http.post("/oauth/token", data=exchange)
            refresh = {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": tokens["refresh_token"],
            }
            rotated = (await http.post("/oauth/token", data=refresh)).json()
            listed = await http.post(
                "/mcp",
                json=_mcp_request("tools/list"),
                headers={
                    "Authorization": f"Bearer {rotated['access_token']}",
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2026-07-28",
                    "Mcp-Method": "tools/list",
                },
            )
            bad_bearer = await http.post(
                "/mcp", json={}, headers={"Authorization": "Bearer mcp_at_not-a-token"}
            )
            reused = await http.post("/oauth/token", data=refresh)
            revoked = await http.post("/oauth/revoke", data={"token": rotated["access_token"]})

    assert refused.status_code == 302
    assert replayed_code.json()["error"] == "invalid_grant"
    assert listed.status_code == 200, listed.text
    assert "get_account" in listed.text
    assert bad_bearer.status_code == 401
    assert reused.json()["error"] == "invalid_grant"
    assert revoked.status_code == 200
    assert revoked.content == b""

    events = {log["event"] for log in logs}
    assert {
        "mcp.oauth.registered",
        "mcp.oauth.authorize.rejected",
        "mcp.oauth.consent.decided",
        "mcp.oauth.token.issued",
        "mcp.oauth.refresh.reused",
        "mcp.auth.rejected",
    } <= events
    stdlib = [
        f"{record.getMessage()} {record.exc_text or ''}"
        for record in caplog.records
        # The test's own HTTP client logs the URLs it requests; that is not the server.
        if record.name.startswith(_SERVER_LOGGERS)
    ]
    written = repr(logs) + repr(stdlib)
    secrets = {
        "access token": tokens["access_token"],
        "refresh token": tokens["refresh_token"],
        "rotated access token": rotated["access_token"],
        "rotated refresh token": rotated["refresh_token"],
        "code": code,
        "verifier": VERIFIER,
        "state": _STATE,
        "request id": request_id,
        "session token": session_token,
        "bad bearer": "mcp_at_not-a-token",
        "redirect query": "code=",
    }
    assert [name for name, value in secrets.items() if value in written] == []
    assert client_id not in written, "client ids are logged truncated"
