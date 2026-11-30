"""Settings of Suno generation (S2b, prompt §2): the locked defaults, the switch on top of the Suno
link, the startup checks, and the SG-11 bound on the submit deadline."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from src.core.suno_scopes import SUNO_SPEND_SCOPE
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from src.core.config import Settings

pytestmark = pytest.mark.unit

_DAY_S = 24 * 60 * 60
_VALID: dict[str, Any] = {
    "studio_enabled": True,
    "suno_link_enabled": True,
    "suno_generation_enabled": True,
    "suno_client_id": "client-id",
    "suno_client_secret": "client-secret",
    "suno_redirect_uri": "https://staging.synthara.app/v1/integrations/suno/callback",
    "suno_download_host_suffixes": "cdn1.suno.ai, suno-data-uploads.s3.amazonaws.com",
    "external_token_keys": {"k1": base64.b64encode(bytes(range(32))).decode()},
    "external_token_active_key": "k1",
    "redis_url": "redis://localhost:6379/0",
}


def _build(**overrides: Any) -> Settings:
    return hermetic_settings(**{**_VALID, **overrides})


def test_the_defaults_are_the_locked_ones() -> None:
    settings = hermetic_settings()

    assert settings.suno_generation_enabled is False
    assert settings.suno_generate_scopes == "credits:spend"
    assert settings.suno_generations_per_user_per_hour == 20
    assert settings.suno_generations_active_per_user == 3
    assert settings.suno_generation_worker_in_process is True
    assert settings.suno_generation_poll_interval_seconds == 3.0
    assert settings.suno_generation_batch_size == 20
    assert settings.suno_generation_submit_deadline_seconds == 600
    assert settings.suno_generation_deadline_seconds == 900
    assert settings.suno_stream_host_suffixes == ""
    assert SUNO_SPEND_SCOPE == "credits:spend"


def test_a_complete_configuration_loads() -> None:
    assert _build().suno_generation_active


@pytest.mark.parametrize(
    "off",
    [{"studio_enabled": False}, {"suno_link_enabled": False}, {"suno_generation_enabled": False}],
    ids=["studio", "link", "generation"],
)
def test_generation_is_served_only_with_all_three_switches(off: dict[str, bool]) -> None:
    assert not _build(**off).suno_generation_active


def test_a_disabled_generation_never_blocks_boot() -> None:
    # Nothing generation-specific is checked while it is not served.
    settings = _build(
        suno_generation_enabled=False,
        suno_download_host_suffixes="cdn1.suno.ai",
        suno_generate_scopes="",
        suno_stream_host_suffixes="com",
    )

    assert not settings.suno_generation_active


@pytest.mark.parametrize(
    "suffixes",
    [
        "suno-data-uploads.s3.amazonaws.com",
        "s3.amazonaws.com",
        "cdn1.suno.ai,SUNO-DATA-UPLOADS.S3.AMAZONAWS.COM.",
    ],
)
def test_the_download_suffixes_may_cover_the_generated_songs_host(suffixes: str) -> None:
    assert _build(suno_download_host_suffixes=suffixes).suno_generation_active


@pytest.mark.parametrize(
    "suffixes",
    ["cdn1.suno.ai", "data-uploads.s3.amazonaws.com", "evil-suno-data-uploads.s3.amazonaws.com"],
    ids=["other", "not-a-label-boundary", "lookalike"],
)
def test_download_suffixes_that_miss_that_host_fail_boot_naming_the_setting(
    suffixes: str,
) -> None:
    with pytest.raises(ValidationError) as caught:
        _build(suno_download_host_suffixes=suffixes)

    assert "suno_download_host_suffixes" in str(caught.value)


def test_generate_scopes_without_spending_fail_boot() -> None:
    with pytest.raises(ValidationError) as caught:
        _build(suno_generate_scopes="library:read")

    assert "suno_generate_scopes" in str(caught.value)


@pytest.mark.parametrize("suffixes", ["com", "https://cdn1.suno.ai", "10.0.0.1"])
def test_a_bad_stream_suffix_fails_boot_naming_the_setting(suffixes: str) -> None:
    with pytest.raises(ValidationError) as caught:
        _build(suno_stream_host_suffixes=suffixes)

    assert "suno_stream_host_suffixes" in str(caught.value)


def test_the_submit_deadline_stays_below_sunos_idempotency_window() -> None:
    """SG-11: Suno keeps an idempotency key at least 24 hours; a retry after that would pay for a
    second generation. The default is far below it, and the setting cannot reach it."""
    assert hermetic_settings().suno_generation_submit_deadline_seconds < _DAY_S
    assert _build(suno_generation_submit_deadline_seconds=_DAY_S - 1).suno_generation_active
    with pytest.raises(ValidationError) as caught:
        _build(suno_generation_submit_deadline_seconds=_DAY_S)

    assert "suno_generation_submit_deadline_seconds" in str(caught.value)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("suno_generation_submit_deadline_seconds", 59),
        ("suno_generation_deadline_seconds", 119),
        ("suno_generation_poll_interval_seconds", 0),
        ("suno_generation_batch_size", 0),
        ("suno_generations_per_user_per_hour", 0),
        ("suno_generations_active_per_user", 0),
    ],
)
def test_each_bound_is_enforced(name: str, value: int) -> None:
    with pytest.raises(ValidationError):
        hermetic_settings(**{name: value})
