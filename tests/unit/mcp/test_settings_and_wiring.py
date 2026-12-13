"""MCP's settings validation, URLs, rate limits and the header-forwarding handler."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from litestar import Litestar, get
from litestar.exceptions import HTTPException, NotAuthorizedException
from litestar.routes import HTTPRoute
from litestar.testing import TestClient
from pydantic import ValidationError

from src.api.middleware.rate_limit import build_rate_limit_config
from src.api.security.mcp import build_mcp_endpoints, is_mcp_surface_path
from src.api.security.nul_characters import refuse_nul_characters
from src.core.config import Settings

pytestmark = pytest.mark.unit

_VALID: dict[str, Any] = {
    "_env_file": None,
    "mcp_enabled": True,
    "api_public_url_vex": "https://api.vex.pics",
    "api_public_url_synthara": "https://api.synthara.app",
    "redis_url": "redis://redis:6379/0",
}


def _settings(**overrides: Any) -> Settings:
    return Settings(**{**_VALID, **overrides})


def test_every_mcp_url_is_built_from_the_configured_api_url() -> None:
    endpoints = build_mcp_endpoints(_settings(app_url_synthara="https://app.synthara.app/"))

    synthara = endpoints["synthara"]
    assert synthara.issuer == "https://api.synthara.app"
    assert synthara.resource == "https://api.synthara.app/mcp"
    assert synthara.prm_url == ("https://api.synthara.app/.well-known/oauth-protected-resource/mcp")
    assert synthara.consent_url_base == "https://app.synthara.app/connect/authorize"
    assert endpoints["vex"].resource == "https://api.vex.pics/mcp"


@pytest.mark.parametrize(
    ("host", "served"),
    [
        ("api.synthara.app", True),
        ("API.Synthara.App", True),
        ("api.synthara.app:443", True),
        ("api.synthara.app:8443", False),
        ("synthara.app", False),
        ("api.synthara.app.evil.example", False),
        ("", False),
    ],
)
def test_only_the_configured_api_host_is_served(host: str, served: bool) -> None:
    assert build_mcp_endpoints(_settings())["synthara"].serves(host) is served


def test_nothing_is_served_when_mcp_is_off() -> None:
    assert build_mcp_endpoints(_settings(mcp_enabled=False)) == {}


@pytest.mark.parametrize(
    "path",
    [
        "/mcp",
        "/mcp/",
        "/oauth/token",
        "/oauth/authorize",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource/mcp",
        "/v1/mcp/connections",
    ],
)
def test_the_mcp_surface(path: str) -> None:
    assert is_mcp_surface_path(path)


@pytest.mark.parametrize("path", ["/", "/mcpx", "/v1/auth/oauth/google/authorize", "/v1/library/"])
def test_other_paths_are_not_the_mcp_surface(path: str) -> None:
    assert not is_mcp_surface_path(path)


@pytest.mark.parametrize(
    "overrides",
    [
        {"api_public_url_synthara": None},
        {"api_public_url_vex": None},
        {"api_public_url_synthara": "https://api.synthara.app/mcp"},
        {"api_public_url_synthara": "https://api.synthara.app/"},
        {"api_public_url_synthara": "https://api.synthara.app?x=1"},
        {"api_public_url_synthara": "http://api.synthara.app", "debug": True},
        {"api_public_url_synthara": "http://localhost:8000", "debug": False},
        {"redis_url": None},
    ],
    ids=[
        "no-synthara-url",
        "no-vex-url",
        "url-with-path",
        "trailing-slash",
        "url-with-query",
        "http-not-localhost",
        "http-localhost-without-debug",
        "no-redis",
    ],
)
def test_startup_fails_on_an_unusable_configuration(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match=r"MCP_ENABLED|API_PUBLIC_URL|REDIS_URL"):
        _settings(**overrides)


def test_http_on_localhost_is_allowed_in_debug() -> None:
    settings = _settings(api_public_url_synthara="http://localhost:8000", debug=True)

    assert build_mcp_endpoints(settings)["synthara"].resource == "http://localhost:8000/mcp"


def test_an_unconfigured_deployment_is_not_validated() -> None:
    assert not _settings(mcp_enabled=False, api_public_url_synthara=None).mcp_enabled


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", []),
        ('["https://inspector.example"]', ["https://inspector.example"]),
        (
            '["https://Playground.Example:443", "https://playground.example"]',
            ["https://playground.example"],
        ),
    ],
)
def test_allowed_origins_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: list[str]
) -> None:
    monkeypatch.setenv("MCP_ALLOWED_ORIGINS", raw)

    assert _settings().mcp_allowed_origins == expected


@pytest.mark.parametrize(
    "origin",
    [
        "*",
        "https://example.com/path",
        "http://example.com",
        "https://u@x.com",
    ],
)
def test_invalid_mcp_allowed_origins_fail_startup(origin: str) -> None:
    with pytest.raises(ValidationError, match="MCP_ALLOWED_ORIGINS"):
        _settings(mcp_allowed_origins=[origin])


def test_debug_localhost_mcp_origin_is_accepted() -> None:
    with pytest.raises(ValidationError, match="MCP_ALLOWED_ORIGINS"):
        _settings(mcp_allowed_origins=["http://localhost:6274"])

    settings = _settings(debug=True, mcp_allowed_origins=["http://localhost:6274"])
    assert settings.mcp_allowed_origins == ["http://localhost:6274"]


def test_product_cors_overlap_is_accepted() -> None:
    settings = _settings(mcp_allowed_origins=["https://synthara.app"])

    assert settings.mcp_allowed_origins == ["https://synthara.app"]


def test_default_mcp_rate_limits() -> None:
    config = build_rate_limit_config(_settings())

    assert config["POST /oauth/register"] == "300/hour"
    assert config["GET /oauth/authorize"] == "30/minute"
    assert config["POST /oauth/token"] == "600/minute"
    assert config["POST /oauth/revoke"] == "600/minute"
    settings = _settings()
    assert settings.rate_limit_mcp_register == "300/hour"
    assert settings.rate_limit_mcp_token == "600/minute"
    assert settings.rate_limit_mcp_tools == "120/minute"
    assert settings.mcp_max_unused_clients == 10000


def test_the_http_exception_handler_forwards_headers() -> None:
    handler = importlib.import_module("src.api.app").http_exception_handler

    @get("/guarded", sync_to_thread=False)
    def guarded() -> None:
        raise NotAuthorizedException(headers={"WWW-Authenticate": 'Bearer scope="x"'})

    app = Litestar(route_handlers=[guarded], exception_handlers={HTTPException: handler})
    with TestClient(app) as client:
        response = client.get("/guarded")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer scope="x"'
    assert response.json()["error"] == "unauthorized"


def test_every_route_with_mcp_on_runs_the_nul_character_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plugin brings its own routes; a ``before_request`` of its own would switch the
    app-wide check off for them."""
    settings = _settings()
    module = importlib.import_module("src.api.app")
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "configure_logging", lambda _settings: None)

    handlers = [
        (route.path, handler)
        for route in module.create_app().routes
        if isinstance(route, HTTPRoute)
        for handler in route.route_handlers
    ]

    assert any(path == "/mcp" for path, _ in handlers)
    assert not [
        path
        for path, handler in handlers
        if handler.resolve_before_request() is not refuse_nul_characters
    ]
