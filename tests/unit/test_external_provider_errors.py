"""The wire codes of a connected account's failures (SL-8), rendered by the app's one handler."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from litestar import Litestar, get
from litestar.testing import TestClient

from src.api.app import external_provider_error_handler
from src.api.dependencies.suno import build_suno_stack
from src.api.services.external_accounts import LinkRefused, NotConnected, ReauthRequired
from src.core.enums import ExternalProvider
from src.core.external_providers import ExternalProviderError
from src.integrations.suno.errors import (
    InvalidSunoCursor,
    SunoAccessNotEnabled,
    SunoDownloadNotAllowed,
    SunoDownloadRequiresCredit,
    SunoImportLimit,
    SunoInsufficientCredits,
    SunoProcessing,
    SunoRateLimited,
    SunoSongHasNoLyrics,
    SunoSongNotFound,
    SunoSongNotReady,
    SunoTimingProcessing,
    SunoTimingUnavailable,
    SunoTimingUnmatched,
    SunoUnavailable,
)
from tests.unit.helpers import hermetic_settings

pytestmark = pytest.mark.unit

_TABLE: list[tuple[ExternalProviderError, str, int, str | None, object]] = [
    (NotConnected(ExternalProvider.SUNO), "suno_not_connected", 409, None, None),
    (ReauthRequired(ExternalProvider.SUNO), "suno_reauth_required", 409, None, None),
    (LinkRefused(ExternalProvider.SUNO), "suno_link_refused", 409, None, None),
    (SunoAccessNotEnabled(), "suno_access_not_enabled", 403, None, None),
    (SunoSongNotFound(), "suno_song_not_found", 404, None, None),
    (SunoSongNotReady(), "suno_song_not_ready", 409, None, None),
    (SunoSongHasNoLyrics(), "suno_song_has_no_lyrics", 422, None, None),
    (
        SunoDownloadRequiresCredit(),
        "suno_download_requires_credit",
        409,
        None,
        {"confirm_field": "confirm_download_credit"},
    ),
    (SunoDownloadNotAllowed(), "suno_download_not_allowed", 403, None, None),
    (SunoInsufficientCredits(), "suno_insufficient_credits", 402, None, None),
    (SunoProcessing(), "suno_processing", 409, "10", None),
    (SunoRateLimited(retry_after=77), "suno_rate_limited", 429, "77", None),
    (SunoUnavailable(), "suno_unavailable", 503, None, None),
    (SunoImportLimit(), "suno_import_limit", 429, "3600", None),
    (SunoTimingProcessing(), "suno_timing_processing", 409, "30", None),
    (SunoTimingUnavailable(), "suno_timing_unavailable", 422, None, None),
    (SunoTimingUnmatched(), "suno_timing_unmatched", 422, None, None),
    (InvalidSunoCursor(), "invalid_cursor", 400, None, None),
]


@pytest.mark.parametrize(
    ("error", "code", "status", "retry_after", "detail"),
    _TABLE,
    ids=[case[1] for case in _TABLE],
)
def test_each_failure_has_its_code_status_and_retry_after(
    error: ExternalProviderError,
    code: str,
    status: int,
    retry_after: str | None,
    detail: object,
) -> None:
    @get("/boom", sync_to_thread=False)
    def boom() -> None:
        raise error

    app = Litestar(
        route_handlers=[boom],
        exception_handlers={ExternalProviderError: external_provider_error_handler},
    )

    with TestClient(app=app) as client:
        response = client.get("/boom")

    assert response.status_code == status
    assert response.json() == {
        "error": code,
        "message": error.message,
        "status_code": status,
        "detail": detail,
    }
    assert response.headers.get("retry-after") == retry_after
    assert error.message  # static, and never empty


async def test_the_wiring_builds_from_validated_settings_and_closes() -> None:
    settings = hermetic_settings(
        studio_enabled=True,
        suno_link_enabled=True,
        suno_client_id="client",
        suno_client_secret="secret",
        suno_redirect_uri="https://staging.synthara.app/v1/integrations/suno/callback",
        suno_download_host_suffixes="cdn1.suno.ai, suno.example",
        external_token_keys={"k1": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="},
        external_token_active_key="k1",
        redis_url="redis://localhost:6379/0",
    )

    stack = build_suno_stack(settings, MagicMock(), max_clips=2)

    assert stack.api_http is not stack.download_http
    for client in (stack.api_http, stack.download_http):
        assert "authorization" not in client.headers
        assert client.follow_redirects is False
    await stack.aclose()
    assert stack.api_http.is_closed
    assert stack.download_http.is_closed
