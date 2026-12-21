"""The prices endpoint's authentication, feature filtering, caching and OpenAPI contract."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.openapi.config import OpenAPIConfig
from litestar.testing import AsyncTestClient

from src.api.app import global_exception_handler, http_exception_handler
from src.api.routes.studio_chat import StudioChatController
from src.api.routes.studio_prices import StudioPricesController
from src.api.routes.studio_runs import StudioRunController
from src.api.security.jwt import JWTConfig, JWTService
from src.api.services.token_revocation import TokenRevocationService
from src.core.enums import StudioRunKind
from src.core.product_registry import VEX_CONFIG
from src.studio.pricing import FixedStudioPrices
from tests.legal_support import TEST_LEGAL_REGISTRY
from tests.library_holds_support import SECRET, bearer
from tests.studio_chat_support import make_chat_settings
from tests.studio_runs_support import make_settings

if TYPE_CHECKING:
    from litestar.types import ASGIApp, Receive, Scope, Send

    from src.core.product import ProductConfig

_NO_STUDIO = replace(VEX_CONFIG, features=frozenset({"organizations"}))


def _app(
    *,
    runs_active: bool,
    chat_active: bool,
    config: ProductConfig = VEX_CONFIG,
    prices: FixedStudioPrices | None = None,
) -> Litestar:
    settings = (
        make_chat_settings(
            studio_runs_enabled=runs_active,
            studio_chat_enabled=chat_active,
        )
        if chat_active
        else make_settings(
            studio_runs_enabled=runs_active,
            studio_chat_enabled=False,
        )
    )
    configured_prices = prices or FixedStudioPrices(
        runs=dict.fromkeys(StudioRunKind, 1),
        chat_message_tokens=1,
        memory_draft_tokens=1,
    )

    def _scope(app: ASGIApp) -> ASGIApp:
        async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] in ("http", "websocket"):
                state = scope.setdefault("state", {})
                state["product_config"] = config
                state["product_id"] = config.slug
            await app(scope, receive, send)

        return middleware

    app = Litestar(
        route_handlers=[StudioPricesController],
        dependencies={
            "settings": Provide(lambda: settings, sync_to_thread=False),
            "studio_price_book": Provide(lambda: configured_prices, sync_to_thread=False),
        },
        exception_handlers={
            HTTPException: http_exception_handler,
            Exception: global_exception_handler,
        },
        middleware=[_scope],
    )
    app.state["jwt_service"] = JWTService(JWTConfig(secret_key=SECRET))
    app.state["token_revocation"] = TokenRevocationService(None, max_token_ttl_seconds=0)
    app.state["legal_registry"] = TEST_LEGAL_REGISTRY
    return app


@pytest.fixture(autouse=True)
def studio_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True),
    )


@pytest.mark.asyncio
async def test_prices_require_studio_then_authentication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled_product = _app(runs_active=True, chat_active=True, config=_NO_STUDIO)
    async with AsyncTestClient(app=disabled_product) as client:
        hidden = await client.get("/v1/studio/prices")
    assert hidden.status_code == 404

    enabled = _app(runs_active=True, chat_active=True)
    async with AsyncTestClient(app=enabled) as client:
        unauthenticated = await client.get("/v1/studio/prices")
    assert unauthenticated.status_code == 401

    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=False),
    )
    globally_disabled = _app(runs_active=True, chat_active=True)
    async with AsyncTestClient(app=globally_disabled) as client:
        hidden = await client.get("/v1/studio/prices")
    assert hidden.status_code == 404


@pytest.mark.asyncio
async def test_prices_return_configured_values_and_private_cache_header() -> None:
    prices = FixedStudioPrices(
        runs={kind: index + 2 for index, kind in enumerate(StudioRunKind)},
        chat_message_tokens=11,
        memory_draft_tokens=12,
    )
    app = _app(runs_active=True, chat_active=True, prices=prices)
    async with AsyncTestClient(app=app) as client:
        response = await client.get("/v1/studio/prices", headers=bearer(uuid4()))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "runs": {kind.value: index + 2 for index, kind in enumerate(StudioRunKind)},
        "chat_message": 11,
        "memory_draft": 12,
    }
    assert set(response.headers["cache-control"].split(", ")) == {"private", "max-age=300"}


@pytest.mark.parametrize(
    ("runs_active", "chat_active", "keys"),
    [
        (False, True, {"chat_message", "memory_draft"}),
        (True, False, {"runs"}),
        (False, False, set()),
    ],
)
@pytest.mark.asyncio
async def test_prices_omit_disabled_feature_parts(
    runs_active: bool, chat_active: bool, keys: set[str]
) -> None:
    app = _app(runs_active=runs_active, chat_active=chat_active)
    async with AsyncTestClient(app=app) as client:
        response = await client.get("/v1/studio/prices", headers=bearer(uuid4()))

    assert response.status_code == 200, response.text
    assert set(response.json()) == keys


def test_openapi_declares_price_response_and_optional_expected_token_queries() -> None:
    app = Litestar(
        route_handlers=[StudioPricesController, StudioRunController, StudioChatController],
        openapi_config=OpenAPIConfig(title="Studio prices", version="1"),
    )
    schema = app.openapi_schema.to_schema()
    price_response = schema["paths"]["/v1/studio/prices"]["get"]["responses"]["200"]
    assert price_response["content"]["application/json"]["schema"]["$ref"].endswith(
        "/StudioPricesOut"
    )
    assert "StudioPricesOut" in schema["components"]["schemas"]

    paths = (
        "/v1/studio/tracks/{track_id}/runs",
        "/v1/studio/chats/{chat_id}/messages",
        "/v1/studio/chat-messages/{message_id}/memory-draft",
    )
    for path in paths:
        parameters = schema["paths"][path]["post"]["parameters"]
        expected = next(
            parameter for parameter in parameters if parameter["name"] == "expected_tokens"
        )
        assert expected["in"] == "query"
        assert expected["required"] is False
        nodes = [expected["schema"]]
        schema_nodes = []
        while nodes:
            node = nodes.pop()
            if isinstance(node, dict):
                schema_nodes.append(node)
                nodes.extend(node.values())
            elif isinstance(node, list):
                nodes.extend(node)
        assert any(item.get("type") == "integer" for item in schema_nodes), expected
        assert any(item.get("minimum") == 0 for item in schema_nodes), expected
