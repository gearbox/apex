"""Startup validation of the Suno link settings (SL-2, prompt §2): every missing or invalid
setting fails boot, naming the setting and never a value."""

from __future__ import annotations

import base64
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from src.core.suno_scopes import SUNO_LINK_REQUIRED_SCOPES
from tests.unit.helpers import hermetic_settings

pytestmark = pytest.mark.unit

_KEY = base64.b64encode(bytes(range(32))).decode()
_SECRET = "client-secret-SENTINEL"
_SHORT_KEY = base64.b64encode(b"SENTINEL-too-short").decode()
_VALID: dict[str, Any] = {
    "studio_enabled": True,
    "suno_link_enabled": True,
    "suno_client_id": "client-id-SENTINEL",
    "suno_client_secret": _SECRET,
    "suno_redirect_uri": "https://staging.synthara.app/v1/integrations/suno/callback",
    "suno_download_host_suffixes": "cdn1.suno.ai",
    "external_token_keys": {"k1": _KEY},
    "external_token_active_key": "k1",
    "redis_url": "redis://localhost:6379/0",
}


def _build(**overrides: Any) -> Any:
    return hermetic_settings(**{**_VALID, **overrides})


def test_a_complete_configuration_loads() -> None:
    settings = _build()

    assert settings.suno_link_active
    assert settings.external_token_key_ring() == {"k1": bytes(range(32))}


def test_the_defaults_are_the_locked_ones() -> None:
    settings = hermetic_settings()

    assert settings.suno_link_enabled is False
    assert settings.suno_scopes == "api:v0 library:read download offline_access profile:read"
    assert set(settings.suno_scopes.split()) >= SUNO_LINK_REQUIRED_SCOPES
    assert settings.suno_resource == "https://api.suno.com/mcp"
    assert settings.suno_api_base_url == "https://api.suno.com/v0"
    assert settings.suno_auth_server_metadata_url == (
        "https://studio-api-prod.suno.com/.well-known/oauth-authorization-server"
        "/api/v2/external/oauth"
    )
    assert settings.suno_download_format == "wav"
    assert settings.suno_http_timeout_seconds == 20.0
    assert settings.suno_imports_per_user_per_hour == 30


def test_missing_profile_scope_fails_when_link_active() -> None:
    with pytest.raises(ValidationError, match=r"suno_scopes.*profile:read"):
        _build(suno_scopes="api:v0 library:read download offline_access")


@pytest.mark.parametrize(
    "switches",
    [
        {"studio_enabled": False, "suno_link_enabled": True},
        {"studio_enabled": True, "suno_link_enabled": False},
    ],
    ids=["studio-off", "link-off"],
)
def test_a_link_that_is_not_served_never_blocks_boot(switches: dict[str, bool]) -> None:
    settings = hermetic_settings(**switches)

    assert not settings.suno_link_active


_BROKEN: list[tuple[str, dict[str, Any], str]] = [
    ("no-client-id", {"suno_client_id": " "}, "suno_client_id"),
    ("no-client-secret", {"suno_client_secret": SecretStr("")}, "suno_client_secret"),
    ("no-redirect", {"suno_redirect_uri": ""}, "suno_redirect_uri"),
    ("http-redirect", {"suno_redirect_uri": "http://SENTINEL.test/cb"}, "suno_redirect_uri"),
    ("relative-redirect", {"suno_redirect_uri": "/SENTINEL"}, "suno_redirect_uri"),
    (
        "redirect-fragment",
        {"suno_redirect_uri": "https://SENTINEL.test/cb#x"},
        "suno_redirect_uri",
    ),
    (
        "http-metadata",
        {"suno_auth_server_metadata_url": "http://SENTINEL.test/md"},
        "suno_auth_server_metadata_url",
    ),
    ("http-api", {"suno_api_base_url": "http://SENTINEL.test/v0"}, "suno_api_base_url"),
    ("no-suffixes", {"suno_download_host_suffixes": " , "}, "suno_download_host_suffixes"),
    ("tld-suffix", {"suno_download_host_suffixes": "com"}, "suno_download_host_suffixes"),
    (
        "url-suffix",
        {"suno_download_host_suffixes": "https://SENTINEL.test"},
        "suno_download_host_suffixes",
    ),
    ("no-keys", {"external_token_keys": {}}, "external_token_keys"),
    ("not-base64", {"external_token_keys": {"k1": "SENTINEL!!"}}, "external_token_keys"),
    ("short-key", {"external_token_keys": {"k1": _SHORT_KEY}}, "external_token_keys"),
    ("long-key-id", {"external_token_keys": {"k" * 33: _KEY}}, "external_token_keys"),
    ("empty-key-id", {"external_token_keys": {"": _KEY}}, "external_token_keys"),
    (
        "one-bad-of-two",
        {"external_token_keys": {"k1": _KEY, "old": _SHORT_KEY}},
        "external_token_keys",
    ),
    ("no-active", {"external_token_active_key": ""}, "external_token_active_key"),
    ("unknown-active", {"external_token_active_key": "SENTINEL"}, "external_token_active_key"),
    ("no-redis", {"redis_url": None}, "redis_url"),
]


@pytest.mark.parametrize(
    ("overrides", "named"),
    [case[1:] for case in _BROKEN],
    ids=[case[0] for case in _BROKEN],
)
def test_each_missing_or_invalid_setting_fails_startup_naming_it_and_no_value(
    overrides: dict[str, Any], named: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        _build(**overrides)

    message = str(caught.value)
    assert named in message
    for private in ("SENTINEL", _SECRET, _KEY, _SHORT_KEY):
        assert private not in message, private


def test_the_key_ring_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXTERNAL_TOKEN_KEYS", f'{{"k1":"{_KEY}"}}')

    settings = hermetic_settings(**{k: v for k, v in _VALID.items() if k != "external_token_keys"})

    assert settings.external_token_key_ring() == {"k1": bytes(range(32))}
    assert _KEY not in repr(settings.external_token_keys)


def test_a_malformed_ring_in_the_environment_names_the_setting_not_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXTERNAL_TOKEN_KEYS", f'{{"k1":"{_KEY}"}}}}')

    with pytest.raises(ValidationError) as caught:
        hermetic_settings()

    assert "external_token_keys" in str(caught.value)
    assert _KEY not in str(caught.value)
