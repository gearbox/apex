"""``SERVED_PRODUCTS``: a deployment can leave a product out, and then it is not there."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from litestar import Litestar, get
from litestar.testing import TestClient
from pydantic import ValidationError

from src.api.cors import build_cors_config
from src.api.middleware.product import ProductMiddleware
from src.api.security.mcp import build_mcp_endpoints
from src.core.config import Settings, get_settings
from src.core.enums import Product
from src.core.product_registry import PRODUCT_REGISTRY, SYNTHARA_CONFIG, VEX_CONFIG

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit

_VEX = next(iter(VEX_CONFIG.domains))
_SYNTHARA = next(iter(SYNTHARA_CONFIG.domains))


@pytest.fixture
def synthara_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    monkeypatch.setenv("SERVED_PRODUCTS", '["synthara"]')
    monkeypatch.setenv("DEFAULT_PRODUCT", "synthara")
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


@get("/test")
async def _handler() -> str:
    return "ok"


def _client() -> TestClient[Litestar]:
    return TestClient(Litestar(route_handlers=[_handler], middleware=[ProductMiddleware]))


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_every_product_is_served_by_default(
    monkeypatch: pytest.MonkeyPatch, raw: str | None
) -> None:
    if raw is not None:
        monkeypatch.setenv("SERVED_PRODUCTS", raw)

    settings = Settings()

    assert settings.served_product_configs == tuple(PRODUCT_REGISTRY.values())


@pytest.mark.parametrize("raw", ["[]", '["apex"]', "synthara"])
def test_an_empty_unknown_or_malformed_list_stops_startup(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv("SERVED_PRODUCTS", raw)

    with pytest.raises(ValidationError, match="served_products"):
        Settings()


def test_the_default_product_must_be_served() -> None:
    # Otherwise the container health check, which calls localhost, would get 400 for ever.
    with pytest.raises(ValidationError, match="default_product must be one of served_products"):
        Settings(served_products=frozenset({Product.SYNTHARA}), default_product="vex")


@pytest.mark.usefixtures("synthara_only")
@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": f"https://{_VEX}"},
        {"Host": f"api.{_VEX}"},
        {"X-Product-Id": "vex"},
        {"Origin": f"https://{_VEX}", "Host": f"api.{_SYNTHARA}"},
    ],
)
def test_a_product_that_is_not_served_is_unknown(headers: dict[str, str]) -> None:
    with _client() as client:
        response = client.get("/test", headers=headers)

    assert response.status_code == 400
    assert response.json()["error"] == "unknown_product"


@pytest.mark.usefixtures("synthara_only")
@pytest.mark.parametrize("host", [f"api.{_SYNTHARA}", "localhost"])
def test_the_served_product_still_resolves(host: str) -> None:
    with _client() as client:
        response = client.get("/test", headers={"Host": host})

    assert response.status_code == 200
    assert response.headers["x-product-id"] == "synthara"


def test_cors_allows_only_served_origins(synthara_only: Settings) -> None:
    cors = build_cors_config(synthara_only.served_product_configs, debug=False)

    assert cors.is_origin_allowed(f"https://{_SYNTHARA}")
    assert not cors.is_origin_allowed(f"https://{_VEX}")


def test_mcp_needs_no_url_of_a_product_that_is_not_served() -> None:
    settings = Settings(
        served_products=frozenset({Product.SYNTHARA}),
        default_product="synthara",
        mcp_enabled=True,
        redis_url="redis://localhost:6379/0",
        api_public_url_synthara=f"https://api.{_SYNTHARA}",
    )

    assert set(build_mcp_endpoints(settings)) == {"synthara"}
