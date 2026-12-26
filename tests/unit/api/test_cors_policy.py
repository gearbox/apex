"""Cross-origin JavaScript can read the headers the API sends for it to act on.

The app (``https://<product>``) and the API (``https://api.<product>``) are different origins,
so ``fetch`` hides every response header outside the CORS-safelisted set unless
``Access-Control-Expose-Headers`` names it. A hidden ``Retry-After`` made the frontend fall
back to its own delays (F2f's ``suno_processing`` resends).
"""

from __future__ import annotations

import importlib
from typing import Final

import pytest
from litestar import Litestar, get
from litestar.testing import TestClient

from src.api.app import external_provider_error_handler
from src.api.cors import CORS_EXPOSED_HEADERS, build_cors_config
from src.core.external_providers import ExternalProviderError
from src.core.product_registry import PRODUCT_REGISTRY, VEX_CONFIG
from src.integrations.suno.errors import PROCESSING_RETRY_AFTER_S, SunoProcessing

pytestmark = pytest.mark.unit

_ORIGIN: Final = f"https://{next(iter(VEX_CONFIG.domains))}"
_REQUIRED: Final = {
    "retry-after",
    "x-ratelimit-limit",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
}


def _exposed(value: str | None) -> set[str]:
    return {header.strip().lower() for header in (value or "").split(",") if header.strip()}


def _app() -> Litestar:
    @get("/processing")
    async def processing() -> None:
        raise SunoProcessing

    return Litestar(
        route_handlers=[processing],
        cors_config=build_cors_config(PRODUCT_REGISTRY.values(), debug=False),
        exception_handlers={ExternalProviderError: external_provider_error_handler},
    )


def test_the_policy_exposes_every_header_the_frontend_reads() -> None:
    assert {header.lower() for header in CORS_EXPOSED_HEADERS} == _REQUIRED


@pytest.mark.parametrize("debug", [False, True])
def test_the_app_uses_the_shared_policy(monkeypatch: pytest.MonkeyPatch, debug: bool) -> None:
    from src.core.config import get_settings

    app_module = importlib.import_module("src.api.app")

    monkeypatch.setenv("DEBUG", "true" if debug else "false")
    get_settings.cache_clear()
    try:
        cors = app_module.create_app().cors_config
    finally:
        get_settings.cache_clear()
    expected = build_cors_config(PRODUCT_REGISTRY.values(), debug=debug)
    assert cors is not None
    assert cors.expose_headers == expected.expose_headers
    assert cors.allow_origin_regex == expected.allow_origin_regex


def test_a_handled_error_exposes_its_retry_after() -> None:
    with TestClient(app=_app()) as client:
        response = client.get("/processing", headers={"Origin": _ORIGIN})
    assert response.status_code == 409
    assert response.headers["retry-after"] == str(PROCESSING_RETRY_AFTER_S)
    assert response.headers["access-control-allow-origin"] == _ORIGIN
    assert _exposed(response.headers.get("access-control-expose-headers")) >= _REQUIRED


def test_an_unknown_origin_gets_no_allow_origin() -> None:
    """Without ``Access-Control-Allow-Origin`` the browser hides the whole response, whatever
    else Litestar sends, so exposing headers grants an unknown origin nothing."""
    with TestClient(app=_app()) as client:
        response = client.get("/processing", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers
