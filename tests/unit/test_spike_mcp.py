"""Exercise the spike's credential boundary and MCP dispatch without staging."""

import base64
import hashlib
import json
import re
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from litestar.di import Provide
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from src.api.app import create_app, dependencies
from src.core.config import get_settings
from src.spike_mcp import mcp, oauth


class MemoryRedis:
    def __init__(self) -> None:
        self.data = {}

    def register_script(self, _script):
        return None

    async def get(self, key):
        value = self.data.get(key)
        return value.decode() if isinstance(value, bytes) else value

    async def set(self, key, value, **_kwargs: object):
        self.data[key] = value
        return True

    async def getdel(self, key):
        return self.data.pop(key, None)

    async def delete(self, key):
        return int(self.data.pop(key, None) is not None)


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("https://example.com/callback", True),
        ("http://localhost:3000/callback", True),
        ("http://127.0.0.1:3000/callback", True),
        ("http://[::1]:3000/callback", False),
        ("http://example.com/callback", False),
        ("com.example.app:/callback", True),
        ("com.example.app://callback/path", True),
        ("cursor://callback", True),
        ("file:///etc/passwd", False),
        ("vbscript:x", False),
        ("blob:x", False),
        ("ws://x", False),
        ("javascript:alert(1)", False),
        ("data:text/plain,hello", False),
        ("https://example.com/callback#", False),
        ("https://example.com/callback#fragment", False),
        ("https://example.com/\ncallback", False),
    ],
)
def test_redirect_registration_rules(uri, expected):
    assert oauth.valid_redirect(uri) is expected


def test_consent_displays_private_scheme():
    response = oauth.consent(
        "pending",
        {"client_name": "Cursor", "redirect_uri": "cursor://callback", "scope": "studio:read"},
    )
    assert "Redirect: cursor" in response.content


def test_redirect_matching_ignores_only_loopback_port():
    assert oauth.redirect_matches("http://localhost/callback", "http://localhost:1234/callback")
    assert not oauth.redirect_matches("http://localhost/callback", "http://127.0.0.1:1234/callback")
    assert not oauth.redirect_matches("http://localhost/callback", "http://localhost:1234/other")
    assert not oauth.redirect_matches(
        "https://example.com/callback", "https://example.com:1234/callback"
    )
    assert not oauth.redirect_matches(
        "com.example.app://callback/a", "com.example.app://callback/b"
    )


@pytest.mark.asyncio
async def test_oauth_and_mcp_boundary(monkeypatch):
    monkeypatch.setenv("MCP_SPIKE_ENABLED", "true")
    monkeypatch.setenv("MCP_SPIKE_PUBLIC_URL", "https://staging.synthara.app/mcp")
    monkeypatch.setenv("MCP_SPIKE_ISSUER", "https://staging.synthara.app")
    monkeypatch.setenv("MCP_SPIKE_USER_EMAIL", "spike@example.com")
    monkeypatch.setenv("MCP_SPIKE_APPROVE_SECRET", "test-secret")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    get_settings.cache_clear()
    redis = MemoryRedis()
    monkeypatch.setattr("src.core.redis.init_operational_redis_pool", lambda *_a, **_kw: None)
    monkeypatch.setattr("src.core.redis.get_operational_redis_client", lambda: redis)
    monkeypatch.setattr(oauth, "get_operational_redis_client", lambda: redis)
    monkeypatch.setattr(mcp, "get_operational_redis_client", lambda: redis)
    db = MagicMock(spec=AsyncSession)
    user = MagicMock(display_name="Test", id=UUID("00000000-0000-0000-0000-000000000001"))
    db.execute = AsyncMock(
        return_value=MagicMock(scalar_one=lambda: user, scalar_one_or_none=lambda: user)
    )
    db.scalar = AsyncMock(side_effect=[1, 2, 3])
    monkeypatch.setitem(dependencies, "session", Provide(lambda: db, sync_to_thread=False))
    app = create_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://staging.synthara.app"
    ) as client:
        response = await client.post("/mcp")
        assert response.status_code == 401
        assert (
            response.headers["www-authenticate"]
            == 'Bearer resource_metadata="https://staging.synthara.app/.well-known/oauth-protected-resource/mcp", scope="studio:read"'
        )
        assert (await client.get("/_mcp/spike/account")).status_code == 403
        assert (await client.get("/.well-known/openid-configuration")).status_code == 404
        assert (
            await client.get(
                "/.well-known/oauth-protected-resource/mcp", headers={"Origin": "https://claude.ai"}
            )
        ).status_code == 200
        assert (
            await client.get(
                "/.well-known/oauth-protected-resource/mcp", headers={"Host": "vex.pics"}
            )
        ).status_code == 404

        invalid_name = await client.post(
            "/oauth/register",
            json={"redirect_uris": ["https://example.com/callback"], "client_name": "x" * 129},
        )
        assert invalid_name.status_code == 400
        assert invalid_name.json()["error"] == "invalid_client_metadata"

        registered = await client.post(
            "/oauth/register",
            json={"redirect_uris": ["http://127.0.0.1/callback"], "client_name": "test"},
        )
        assert registered.status_code == 201
        client_id = registered.json()["client_id"]
        verifier = "a" * 43
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        redirect = "http://127.0.0.1:1234/callback"
        with capture_logs() as auth_logs:
            authorized = await client.get(
                "/oauth/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": redirect,
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "scope": "studio:read offline_access",
                    "state": "test-state",
                },
            )
        assert authorized.status_code == 200 and "unverified" in authorized.text
        assert (
            next(event for event in auth_logs if event.get("event") == "mcp_spike.authorize")[
                "scope_requested"
            ]
            == "studio:read offline_access"
        )
        pending = re.search(r'name="pending" value="([^"]+)"', authorized.text).group(1)
        wrong = await client.post(
            "/oauth/authorize/decision",
            data={"pending": pending, "decision": "approve", "secret": "wrong"},
        )
        assert wrong.status_code == 200 and "Incorrect secret" in wrong.text
        approved = await client.post(
            "/oauth/authorize/decision",
            data={"pending": pending, "decision": "approve", "secret": "test-secret"},
        )
        assert approved.status_code == 302
        callback = parse_qs(urlsplit(approved.headers["location"]).query)
        assert callback["state"] == ["test-state"] and callback["iss"] == [
            "https://staging.synthara.app"
        ]
        code = callback["code"][0]
        params = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "redirect_uri": redirect,
            "code_verifier": verifier,
        }
        issued = await client.post("/oauth/token", data=params)
        assert issued.status_code == 200
        assert (await client.post("/oauth/token", data=params)).json()["error"] == "invalid_grant"
        first = issued.json()
        assert first["scope"] == "studio:read"
        assert first["expires_in"] == 900
        refresh = {
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": first["refresh_token"],
        }
        rotated = await client.post("/oauth/token", data=refresh)
        assert (
            rotated.status_code == 200 and rotated.json()["refresh_token"] != first["refresh_token"]
        )
        assert (await client.post("/oauth/token", data=refresh)).json()["error"] == "invalid_grant"
        token = rotated.json()["access_token"]
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json, text/event-stream",
        }
        response = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert response.status_code == 200, response.text
        headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
        listed = await client.post(
            "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
        )
        tools = listed.json()["result"]["tools"]
        account = next(tool for tool in tools if tool["name"] == "get_account")
        assert account["outputSchema"] and account["annotations"]["readOnlyHint"] is True
        result = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_account", "arguments": {}},
            },
        )
        assert result.status_code == 200, result.text
        assert json.loads(result.json()["result"]["content"][0]["text"])["tracks"] == 3
        await client.post(
            "/oauth/revoke", data={"token": rotated.json()["refresh_token"], "client_id": client_id}
        )
        assert (await client.post("/mcp", headers=headers)).status_code == 401
    get_settings.cache_clear()


@pytest_asyncio.fixture
async def spike_setup(monkeypatch):
    monkeypatch.setenv("MCP_SPIKE_ENABLED", "true")
    monkeypatch.setenv("MCP_SPIKE_PUBLIC_URL", "https://staging.synthara.app/mcp")
    monkeypatch.setenv("MCP_SPIKE_ISSUER", "https://staging.synthara.app")
    monkeypatch.setenv("MCP_SPIKE_USER_EMAIL", "spike@example.com")
    monkeypatch.setenv("MCP_SPIKE_APPROVE_SECRET", "secret-for-test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    get_settings.cache_clear()
    redis = MemoryRedis()
    monkeypatch.setattr("src.core.redis.init_operational_redis_pool", lambda *_a, **_kw: None)
    monkeypatch.setattr("src.core.redis.get_operational_redis_client", lambda: redis)
    monkeypatch.setattr(oauth, "get_operational_redis_client", lambda: redis)
    monkeypatch.setattr(mcp, "get_operational_redis_client", lambda: redis)
    db = MagicMock(spec=AsyncSession)
    db.execute = AsyncMock(return_value=MagicMock(scalar_one_or_none=lambda: None))
    monkeypatch.setitem(dependencies, "session", Provide(lambda: db, sync_to_thread=False))
    yield redis, db
    get_settings.cache_clear()


def rejected(logs):
    return [event for event in logs if event.get("event") == "mcp_spike.rejected"][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "reason", "error"),
    [
        (b"{", "body_not_json", "invalid_client_metadata"),
        (b"[]", "body_not_object", "invalid_client_metadata"),
        (
            b'{"redirect_uris":["file:///etc/passwd"]}',
            "redirect_uris_invalid",
            "invalid_redirect_uri",
        ),
        (
            b'{"redirect_uris":["cursor://callback"],"token_endpoint_auth_method":"client_secret_post"}',
            "auth_method_unsupported",
            "invalid_client_metadata",
        ),
        (
            b'{"redirect_uris":["cursor://callback"],"token_endpoint_auth_method":{"client_secret":"secret-for-test"}}',
            "auth_method_unsupported",
            "invalid_client_metadata",
        ),
        (
            json.dumps({"redirect_uris": ["cursor://callback"], "client_name": "x" * 129}).encode(),
            "client_name_invalid",
            "invalid_client_metadata",
        ),
    ],
)
@pytest.mark.usefixtures("spike_setup")
async def test_register_rejections(body, reason, error):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="https://staging.synthara.app"
    ) as client:
        with capture_logs() as logs:
            response = await client.post(
                "/oauth/register", content=body, headers={"Content-Type": "application/json"}
            )
        assert response.status_code == 400 and response.json()["error"] == error
        assert rejected(logs)["reason"] == reason
        assert "secret-for-test" not in str(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "client_unknown",
        "redirect_mismatch",
        "response_type",
        "pkce_method",
        "pkce_challenge_shape",
        "resource_mismatch",
    ],
)
@pytest.mark.usefixtures("spike_setup")
async def test_authorize_rejections(reason):
    await oauth.save("client", "client", {"redirect_uris": ["cursor://callback"]}, 60)
    params = {
        "client_id": "client",
        "redirect_uri": "cursor://callback",
        "response_type": "code",
        "code_challenge_method": "S256",
        "code_challenge": "a" * 43,
        "resource": "https://staging.synthara.app/mcp",
        "scope": "studio:read offline_access",
    }
    changes = {
        "client_unknown": ("client_id", "unknown"),
        "redirect_mismatch": ("redirect_uri", "cursor://other"),
        "response_type": ("response_type", "token"),
        "pkce_method": ("code_challenge_method", "plain"),
        "pkce_challenge_shape": ("code_challenge", "bad"),
        "resource_mismatch": ("resource", "https://staging.synthara.app/mcp/"),
    }
    field, value = changes[reason]
    params[field] = value
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="https://staging.synthara.app"
    ) as client:
        with capture_logs() as logs:
            response = await client.get("/oauth/authorize", params=params)
        assert response.status_code == 400 and response.json()["error"] == "invalid_request"
        assert rejected(logs)["reason"] == reason
        assert rejected(logs)["scope"] == params["scope"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["pending_unknown", "user_not_found", "pending_race"])
async def test_decision_rejections(spike_setup, reason, monkeypatch):
    redis, _ = spike_setup
    if reason != "pending_unknown":
        await oauth.save(
            "pending", "pending", {"redirect_uri": "cursor://callback", "scope": "studio:read"}, 60
        )
    if reason == "pending_race":
        _, db = spike_setup
        db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock)
        monkeypatch.setattr(redis, "getdel", AsyncMock(return_value=None))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="https://staging.synthara.app"
    ) as client:
        with capture_logs() as logs:
            response = await client.post(
                "/oauth/authorize/decision",
                data={"pending": "pending", "decision": "approve", "secret": "secret-for-test"},
            )
        assert response.status_code == 400
        assert rejected(logs)["reason"] == (
            "pending_unknown" if reason == "pending_race" else reason
        )
        assert "secret-for-test" not in str(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "grant_unsupported",
        "grant_unknown",
        "client_mismatch",
        "resource_mismatch",
        "redirect_mismatch",
        "verifier_shape",
        "pkce_failed",
        "already_used",
        "family_revoked",
    ],
)
async def test_token_rejections(spike_setup, reason, monkeypatch):
    redis, _ = spike_setup
    verifier = "verifier-secret-" + "a" * 43
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    code = "code-secret-value"
    data = {
        "client_id": "client",
        "resource": "https://staging.synthara.app/mcp",
        "redirect_uri": "cursor://callback",
        "challenge": challenge,
        "family": "family",
    }
    await oauth.save("code", code, data, 60)
    fields = {
        "grant_type": "authorization_code",
        "client_id": "client",
        "code": code,
        "redirect_uri": "cursor://callback",
        "code_verifier": verifier,
        "resource": data["resource"],
    }
    changes = {
        "grant_unsupported": ("grant_type", "other"),
        "grant_unknown": ("code", "missing"),
        "client_mismatch": ("client_id", "other"),
        "resource_mismatch": ("resource", "other"),
        "redirect_mismatch": ("redirect_uri", "cursor://other"),
        "verifier_shape": ("code_verifier", "short"),
        "pkce_failed": ("code_verifier", "b" * 43),
    }
    if reason in changes:
        field, value = changes[reason]
        fields[field] = value
    if reason == "already_used":
        monkeypatch.setattr(redis, "getdel", AsyncMock(return_value=None))
    if reason == "family_revoked":
        await oauth.save("revoked", "family", {"revoked": True}, 60)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="https://staging.synthara.app"
    ) as client:
        with capture_logs() as logs:
            response = await client.post("/oauth/token", data=fields)
        assert response.status_code == 400
        assert response.json()["error"] == (
            "unsupported_grant_type" if reason == "grant_unsupported" else "invalid_grant"
        )
        assert rejected(logs)["reason"] == reason
        assert all(
            secret not in str(logs) for secret in (code, verifier, challenge, "secret-for-test")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["no_bearer", "token_unknown", "family_revoked"])
@pytest.mark.usefixtures("spike_setup")
async def test_bearer_rejections(reason):
    token = "access-secret-value"
    if reason == "family_revoked":
        await oauth.save("access", token, {"family": "family"}, 60)
        await oauth.save("revoked", "family", {"revoked": True}, 60)
    headers = {} if reason == "no_bearer" else {"Authorization": "Bearer " + token}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="https://staging.synthara.app"
    ) as client:
        with capture_logs() as logs:
            response = await client.post("/mcp", headers=headers)
        assert response.status_code == 401
        assert rejected(logs)["reason"] == reason
        assert token not in str(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(("allowed", "expected"), [("", 403), ("https://claude.ai", 200)])
@pytest.mark.usefixtures("spike_setup")
async def test_origin_and_response_recording(monkeypatch, allowed, expected):
    monkeypatch.setenv("MCP_SPIKE_ALLOWED_ORIGINS", allowed)
    get_settings.cache_clear()
    await oauth.save(
        "access", "token", {"family": "family", "user_id": "user", "scope": "studio:read"}, 60
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="https://staging.synthara.app"
    ) as client:
        with capture_logs() as logs:
            response = await client.post(
                "/mcp",
                headers={
                    "Origin": "https://claude.ai",
                    "Authorization": "Bearer token",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1"},
                    },
                },
            )
        assert response.status_code == expected
        event = next(
            event
            for event in logs
            if event.get("event") == "mcp_spike.request" and event.get("path") == "/mcp"
        )
        if expected == 200:
            assert event["session_id_issued"] is True
            assert event["server_protocol_version"] == response.json()["result"]["protocolVersion"]
            assert event["response_content_type"].startswith("application/json")
