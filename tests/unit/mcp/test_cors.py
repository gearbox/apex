"""Opt-in MCP CORS stays narrow and leaves every other request untouched."""

from __future__ import annotations

import importlib
from typing import Any

import httpx
import pytest
from limits.aio.storage import MemoryStorage

from src.api.mcp.cors import (
    MCP_CORS_EXPOSED_HEADERS,
    MCP_CORS_MAX_AGE_SECONDS,
    McpCorsMiddleware,
    build_mcp_cors_policy,
)
from src.api.security.mcp import MCP_PATH, build_mcp_endpoints
from src.core.config import Settings
from src.core.product_registry import SYNTHARA_CONFIG
from src.oauth_server import (
    AUTHORIZATION_SERVER_METADATA_PATH,
    PROTECTED_RESOURCE_METADATA_PREFIX,
    REGISTRATION_PATH,
    REVOCATION_PATH,
    TOKEN_PATH,
)

pytestmark = pytest.mark.unit

_ORIGIN = "https://playground.example"
_HOST = "api.synthara.app"
_REQUESTED_HEADERS = "authorization, content-type, mcp-protocol-version"


def _settings(**overrides: Any) -> Settings:
    return Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        **{
            "mcp_enabled": True,
            "api_public_url_vex": "https://api.vex.pics",
            "api_public_url_synthara": "https://api.synthara.app",
            "redis_url": "redis://redis:6379/0",
            "mcp_allowed_origins": [_ORIGIN],
            **overrides,
        },
    )


def _policy(*, origins: list[str] | None = None, enabled: bool = True):
    settings = _settings(
        mcp_enabled=enabled,
        mcp_allowed_origins=[_ORIGIN] if origins is None else origins,
    )
    return build_mcp_cors_policy(settings, build_mcp_endpoints(settings))


def _scope(
    path: str,
    *,
    method: str = "OPTIONS",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [
            (key.lower().encode("ascii"), value.encode("latin-1"))
            for key, value in (headers or {}).items()
        ],
        "server": (_HOST, 443),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }


async def _run(app: Any, scope: dict[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await app(scope, receive, send)
    return messages


def _response_headers(message: dict[str, Any]) -> dict[str, str]:
    return {key.decode().lower(): value.decode() for key, value in message.get("headers", [])}


def _header_values(message: dict[str, Any], name: str) -> list[str]:
    expected = name.lower().encode("ascii")
    return [
        value.decode("latin-1")
        for key, value in message.get("headers", [])
        if key.lower() == expected
    ]


def _preflight(method: str) -> dict[str, str]:
    return {
        "Host": _HOST,
        "Origin": _ORIGIN,
        "Access-Control-Request-Method": method,
        "Access-Control-Request-Headers": _REQUESTED_HEADERS,
    }


async def test_preflight_from_a_configured_origin_is_answered() -> None:
    policy = _policy()
    assert policy is not None
    calls = 0

    async def inner(_scope: Any, _receive: Any, _send: Any) -> None:
        nonlocal calls
        calls += 1

    middleware = McpCorsMiddleware(inner, policy)
    paths = {
        MCP_PATH: "POST",
        REGISTRATION_PATH: "POST",
        TOKEN_PATH: "POST",
        REVOCATION_PATH: "POST",
        f"{PROTECTED_RESOURCE_METADATA_PREFIX}{MCP_PATH}": "GET",
        AUTHORIZATION_SERVER_METADATA_PATH: "GET",
    }
    for path, method in paths.items():
        messages = await _run(middleware, _scope(path, headers=_preflight(method)))
        response_headers = _response_headers(messages[0])
        assert messages[0]["status"] == 204
        assert response_headers == {
            "access-control-allow-origin": _ORIGIN,
            "vary": "Origin",
            "access-control-allow-methods": method,
            "access-control-max-age": str(MCP_CORS_MAX_AGE_SECONDS),
            "access-control-allow-headers": _REQUESTED_HEADERS,
        }
        assert "access-control-allow-credentials" not in response_headers
        assert messages[1] == {
            "type": "http.response.body",
            "body": b"",
            "more_body": False,
        }
    assert calls == 0


@pytest.mark.parametrize(
    "headers",
    [
        _preflight("GET"),
        {
            **_preflight("POST"),
            "Access-Control-Request-Headers": "authorization, x-evil",
        },
    ],
    ids=["method", "header"],
)
async def test_disallowed_method_or_header_is_refused(headers: dict[str, str]) -> None:
    policy = _policy()
    assert policy is not None

    async def inner(_scope: Any, _receive: Any, _send: Any) -> None:
        pytest.fail("a refused preflight must not call the inner app")

    messages = await _run(
        McpCorsMiddleware(inner, policy),
        _scope(MCP_PATH, headers=headers),
    )
    response_headers = _response_headers(messages[0])
    assert messages[0]["status"] == 400
    assert messages[1]["body"] == b"Disallowed CORS method or headers"
    assert not any(name.startswith("access-control-allow-") for name in response_headers)


async def test_actual_response_exposes_the_challenge() -> None:
    policy = _policy()
    assert policy is not None
    chunks = [b"first", b"second"]

    async def inner(_scope: Any, _receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"www-authenticate", b'Bearer resource_metadata="https://api.example/prm"'),
                    (b"vary", b"Accept-Encoding"),
                ],
            }
        )
        for index, chunk in enumerate(chunks):
            await send(
                {
                    "type": "http.response.body",
                    "body": chunk,
                    "more_body": index < len(chunks) - 1,
                }
            )

    messages = await _run(
        McpCorsMiddleware(inner, policy),
        _scope(MCP_PATH, method="POST", headers={"Host": _HOST, "Origin": _ORIGIN}),
    )
    response_headers = _response_headers(messages[0])
    assert messages[0]["status"] == 401
    assert response_headers["access-control-allow-origin"] == _ORIGIN
    assert response_headers["access-control-expose-headers"] == ", ".join(MCP_CORS_EXPOSED_HEADERS)
    assert "access-control-allow-credentials" not in response_headers
    assert response_headers["vary"] == "Accept-Encoding, Origin"
    assert response_headers["www-authenticate"].startswith("Bearer ")
    assert [message["body"] for message in messages[1:]] == chunks


@pytest.mark.parametrize(
    ("path", "method"),
    [
        (MCP_PATH, "POST"),
        (f"{PROTECTED_RESOURCE_METADATA_PREFIX}{MCP_PATH}", "GET"),
        (AUTHORIZATION_SERVER_METADATA_PATH, "GET"),
        (REGISTRATION_PATH, "POST"),
        (TOKEN_PATH, "POST"),
        (REVOCATION_PATH, "POST"),
    ],
)
@pytest.mark.parametrize("status", [200, 401], ids=["success", "unauthorized"])
async def test_mcp_cors_never_allows_credentials(path: str, method: str, status: int) -> None:
    policy = _policy()
    assert policy is not None

    async def inner(_scope: Any, _receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"access-control-allow-origin", b"https://inner.example"),
                    (b"access-control-allow-origin", b"https://duplicate.example"),
                    (b"access-control-expose-headers", b"X-RateLimit-Limit"),
                    (b"access-control-allow-credentials", b"true"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"response"})

    messages = await _run(
        McpCorsMiddleware(inner, policy),
        _scope(path, method=method, headers={"Host": _HOST, "Origin": _ORIGIN}),
    )

    assert messages[0]["status"] == status
    assert _header_values(messages[0], "Access-Control-Allow-Origin") == [_ORIGIN]
    assert _header_values(messages[0], "Access-Control-Expose-Headers") == [
        ", ".join(MCP_CORS_EXPOSED_HEADERS)
    ]
    assert not _header_values(messages[0], "Access-Control-Allow-Credentials")


async def test_other_paths_and_origins_are_untouched() -> None:
    policy = _policy()
    assert policy is not None
    sent_by_inner: list[Any] = []

    async def inner(scope: Any, _receive: Any, send: Any) -> None:
        sent_by_inner.append((scope, send))
        await send({"type": "http.response.start", "status": 400, "headers": []})
        await send({"type": "http.response.body", "body": b"inner"})

    middleware = McpCorsMiddleware(inner, policy)
    cases = [
        ("/v1/mcp/connections", _preflight("POST")),
        ("/oauth/authorize", _preflight("GET")),
        ("/not-mcp", _preflight("GET")),
        (
            MCP_PATH,
            {**_preflight("POST"), "Origin": "https://unlisted.example"},
        ),
        (
            MCP_PATH,
            {**_preflight("POST"), "Host": "api.other.example"},
        ),
    ]
    for path, headers in cases:
        scope = _scope(path, headers=headers)
        messages = await _run(middleware, scope)
        assert messages[0]["status"] == 400
        assert "access-control-allow-origin" not in _response_headers(messages[0])
        assert sent_by_inner[-1][0] is scope
        assert "access-control-allow-origin" not in _response_headers(messages[0])
    assert len(sent_by_inner) == len(cases)


async def test_streaming_response_passes_through() -> None:
    policy = _policy()
    assert policy is not None
    body_messages = [
        {"type": "http.response.body", "body": b"event: one\n\n", "more_body": True},
        {"type": "http.response.body", "body": b"event: two\n\n", "more_body": False},
    ]

    async def inner(_scope: Any, _receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        for message in body_messages:
            await send(message)

    messages = await _run(
        McpCorsMiddleware(inner, policy),
        _scope(MCP_PATH, method="POST", headers={"Host": _HOST, "Origin": _ORIGIN}),
    )
    assert _response_headers(messages[0])["access-control-allow-origin"] == _ORIGIN
    assert messages[1:] == body_messages


def test_policy_is_limited_to_the_served_api_authority() -> None:
    policy = _policy()
    assert policy is not None
    assert policy.applies(path=MCP_PATH, origin=_ORIGIN, host=_HOST)
    assert not policy.applies(path=MCP_PATH, origin=_ORIGIN, host="api.synthara.app:8443")
    assert not policy.applies(path=MCP_PATH, origin="https://unlisted.example", host=_HOST)


@pytest.mark.parametrize(
    ("enabled", "origins"),
    [(True, []), (False, [_ORIGIN])],
    ids=["empty-origins", "mcp-disabled"],
)
def test_no_policy_when_disabled_or_unconfigured(enabled: bool, origins: list[str]) -> None:
    assert _policy(origins=origins, enabled=enabled) is None


def test_no_policy_keeps_litestar_asgi_handler_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("src.api.app")
    settings = _settings(mcp_enabled=False, mcp_allowed_origins=[])
    real_litestar = module.Litestar
    original_handlers: list[Any] = []

    def capture_litestar(*args: Any, **kwargs: Any) -> Any:
        application = real_litestar(*args, **kwargs)
        original_handlers.append(application.asgi_handler)
        return application

    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "configure_logging", lambda _settings: None)
    monkeypatch.setattr(module, "Litestar", capture_litestar)

    application = module.create_app()

    assert application.asgi_handler is original_handlers[0]


async def test_overlapping_origin_is_owned_by_the_mcp_layer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = "http://localhost:6274"
    settings = _settings(debug=True, mcp_allowed_origins=[origin])
    module = importlib.import_module("src.api.app")
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "configure_logging", lambda _settings: None)
    monkeypatch.setattr(
        "src.api.middleware.product.resolve_product_by_domain",
        lambda hostname: SYNTHARA_CONFIG if hostname == "api.synthara.app" else None,
    )
    monkeypatch.setattr("src.api.middleware.rate_limit._limiter_storage", MemoryStorage())
    application = module.create_app()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="https://api.synthara.app"
    ) as client:
        mcp_preflight = await client.options(
            MCP_PATH,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": _REQUESTED_HEADERS,
            },
        )
        unauthenticated = await client.post(
            MCP_PATH,
            content="{}",
            headers={"Origin": origin, "Content-Type": "application/json"},
        )
        product_preflight = await client.options(
            "/v1/auth/login",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )

    assert mcp_preflight.status_code == 204
    assert mcp_preflight.headers["access-control-allow-headers"] == _REQUESTED_HEADERS
    assert mcp_preflight.headers["access-control-max-age"] == str(MCP_CORS_MAX_AGE_SECONDS)

    assert unauthenticated.status_code == 401, unauthenticated.text
    assert unauthenticated.headers.get_list("access-control-allow-origin") == [origin]
    assert unauthenticated.headers.get_list("access-control-expose-headers") == [
        ", ".join(MCP_CORS_EXPOSED_HEADERS)
    ]
    assert (
        "x-ratelimit-limit" not in unauthenticated.headers["access-control-expose-headers"].lower()
    )
    assert "access-control-allow-credentials" not in unauthenticated.headers

    assert product_preflight.status_code == 204
    assert product_preflight.headers["access-control-allow-origin"] == origin
    assert product_preflight.headers["access-control-allow-credentials"] == "true"
    assert "POST" in product_preflight.headers["access-control-allow-methods"]
    assert "content-type" in product_preflight.headers["access-control-allow-headers"].lower()
