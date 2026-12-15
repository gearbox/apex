"""Every Suno route answers 404 while the link is off (SL-2, SL-11.6), and the pieces of the
connect flow that need no database: the guard order, the route table and the Redis flow store."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from litestar import Litestar
from litestar.exceptions import NotFoundException
from litestar.testing import AsyncTestClient

from src.api.routes.integrations_suno import SunoImportController, SunoIntegrationController
from src.api.security.studio import studio_feature_guard, suno_link_guard
from src.api.services.oauth.flow_store import SUNO_LINK_PREFIX, RedisOAuthFlowStore
from src.api.services.oauth.models import SunoLinkFlow
from src.core.product_registry import SYNTHARA_CONFIG

if TYPE_CHECKING:
    from litestar.types import ASGIApp, Receive, Scope, Send

    from src.core.product import ProductConfig

pytestmark = pytest.mark.unit

_ID = "00000000-0000-0000-0000-000000000001"
SUNO_REQUESTS = [
    ("POST", "/v1/integrations/suno/authorize"),
    ("GET", "/v1/integrations/suno/callback?state=s&code=c"),
    ("GET", "/v1/integrations/suno"),
    ("DELETE", "/v1/integrations/suno"),
    ("GET", "/v1/integrations/suno/songs"),
    ("GET", "/v1/integrations/suno/songs/song-123"),
    ("POST", f"/v1/studio/tracks/{_ID}/imports/suno-song"),
    ("POST", f"/v1/studio/audio/{_ID}/timelines/imports/suno"),
    ("POST", f"/v1/studio/audio/{_ID}/artwork/imports/suno"),
]
_CONTROLLERS = [SunoIntegrationController, SunoImportController]
SUNO_IDS = [f"{method}-{path.split('?')[0]}" for method, path in SUNO_REQUESTS]


def _switches(*, studio: bool, link: bool) -> Any:
    return lambda: SimpleNamespace(studio_enabled=studio, suno_link_active=studio and link)


@pytest.mark.parametrize("active", [False, True])
async def test_the_guard_follows_the_link_switch(
    active: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings", lambda: SimpleNamespace(suno_link_active=active)
    )
    if active:
        await suno_link_guard(None, None)  # type: ignore[arg-type]
    else:
        with pytest.raises(NotFoundException):
            await suno_link_guard(None, None)  # type: ignore[arg-type]


def test_the_feature_and_link_guards_run_before_any_authentication() -> None:
    assert list(SunoIntegrationController.guards or []) == [studio_feature_guard, suno_link_guard]
    app = Litestar(route_handlers=_CONTROLLERS, openapi_config=None)
    for route in app.routes:
        for handler in route.route_handlers:  # type: ignore[union-attr]
            if handler.http_methods == {"OPTIONS"}:
                continue
            names = [guard.__name__ for guard in handler.resolve_guards()]
            assert names[:2] == ["studio_feature_guard", "suno_link_guard"], route.path
            expected_auth = [] if route.path.endswith("/callback") else ["auth_guard"]
            assert names[2:] == expected_auth, route.path


def _app(product: ProductConfig) -> Litestar:
    def middleware_factory(app: ASGIApp) -> ASGIApp:
        async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http":
                state = scope.setdefault("state", {})
                state["product_config"] = product
                state["product_id"] = product.slug
            await app(scope, receive, send)

        return middleware

    return Litestar(route_handlers=_CONTROLLERS, middleware=[middleware_factory])


@pytest.mark.parametrize(
    ("studio", "link"),
    [(False, True), (True, False), (False, False)],
    ids=["no-studio", "no-link", "off"],
)
@pytest.mark.parametrize(("method", "path"), SUNO_REQUESTS, ids=SUNO_IDS)
async def test_every_suno_route_is_404_while_off_even_unauthenticated(
    method: str, path: str, studio: bool, link: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.api.security.studio.get_settings", _switches(studio=studio, link=link))
    async with AsyncTestClient(app=_app(SYNTHARA_CONFIG)) as client:
        response = await client.request(method, path)

    assert response.status_code == 404


@pytest.mark.parametrize(("method", "path"), SUNO_REQUESTS, ids=SUNO_IDS)
async def test_a_product_without_the_studio_feature_sees_nothing(
    method: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("src.api.security.studio.get_settings", _switches(studio=True, link=True))
    product = replace(SYNTHARA_CONFIG, features=frozenset())
    async with AsyncTestClient(app=_app(product)) as client:
        response = await client.request(method, path)

    assert response.status_code == 404


def test_the_route_table_is_exactly_the_documented_endpoints() -> None:
    app = Litestar(route_handlers=_CONTROLLERS, openapi_config=None)
    found = sorted(
        (method, route.path)
        for route in app.routes
        for method in route.methods  # type: ignore[union-attr]
        if method not in {"HEAD", "OPTIONS"}
    )

    assert found == sorted(
        [
            ("POST", "/v1/integrations/suno/authorize"),
            ("GET", "/v1/integrations/suno/callback"),
            ("GET", "/v1/integrations/suno"),
            ("DELETE", "/v1/integrations/suno"),
            ("GET", "/v1/integrations/suno/songs"),
            ("GET", "/v1/integrations/suno/songs/{song_id:str}"),
            ("POST", "/v1/studio/tracks/{track_id:uuid}/imports/suno-song"),
            ("POST", "/v1/studio/audio/{audio_id:uuid}/timelines/imports/suno"),
            ("POST", "/v1/studio/audio/{audio_id:uuid}/artwork/imports/suno"),
        ]
    )


async def test_the_redis_store_consumes_a_link_flow_with_getdel() -> None:
    redis = AsyncMock()
    store = RedisOAuthFlowStore(lambda: redis)
    flow = SunoLinkFlow(
        user_id=uuid4(),
        product_id="synthara",
        code_verifier="verifier",
        binding_hash="hash",
        return_to=None,
    )

    await store.put_suno_link("state-1", flow, 600)
    stored = redis.set.await_args
    redis.getdel.return_value = stored.args[1]
    taken = await store.take_suno_link("state-1")

    assert SUNO_LINK_PREFIX == "oauth:suno-link:"
    assert (stored.args[0], stored.kwargs) == ("oauth:suno-link:state-1", {"ex": 600})
    redis.getdel.assert_awaited_once_with("oauth:suno-link:state-1")
    redis.get.assert_not_called()
    assert taken == flow


@pytest.mark.parametrize("stored", [None, b"not json", b'{"user_id":1}'])
async def test_a_missing_or_unreadable_flow_is_absent(stored: bytes | None) -> None:
    redis = AsyncMock()
    redis.getdel.return_value = stored

    assert await RedisOAuthFlowStore(lambda: redis).take_suno_link("state-1") is None
