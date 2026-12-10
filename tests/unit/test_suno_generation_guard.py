"""Every route of Suno generation answers 404 while it is off (S2b, prompt §11.9), the switches run
before authentication, and the app registers exactly the documented routes."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from litestar import Litestar
from litestar.exceptions import NotFoundException
from litestar.openapi import OpenAPIConfig
from litestar.testing import AsyncTestClient

from src.api.routes.content import ContentProxyController
from src.api.routes.integrations_suno import SunoAccountController
from src.api.routes.studio_suno_generations import StudioSunoGenerationController
from src.api.security.studio import suno_generation_guard
from src.core.product_registry import SYNTHARA_CONFIG

if TYPE_CHECKING:
    from litestar.types import ASGIApp, Receive, Scope, Send

    from src.core.product import ProductConfig

pytestmark = pytest.mark.unit

_ID = "00000000-0000-0000-0000-000000000001"
REQUESTS = [
    ("POST", f"/v1/studio/tracks/{_ID}/suno-generations"),
    ("GET", f"/v1/studio/tracks/{_ID}/suno-generations"),
    ("GET", f"/v1/studio/suno-generations/{_ID}"),
    ("POST", f"/v1/studio/suno-songs/{_ID}/keep"),
    ("DELETE", f"/v1/studio/suno-songs/{_ID}"),
    ("GET", "/v1/integrations/suno/account"),
    ("GET", "/v1/integrations/suno/voices"),
]
_IDS = [f"{method}-{path}" for method, path in REQUESTS]
_CONTROLLERS: list[Any] = [
    StudioSunoGenerationController,
    SunoAccountController,
    ContentProxyController,
]
# The content routes that predate generation, which this file does not judge.
_OTHER_CONTENT = ("/outputs/", "/uploads/", "/feedback/")


def _switches(*, studio: bool, link: bool, generation: bool) -> Any:
    return lambda: SimpleNamespace(
        studio_enabled=studio,
        suno_link_active=studio and link,
        suno_generation_active=studio and link and generation,
    )


@pytest.mark.parametrize("active", [False, True])
async def test_the_guard_follows_the_generation_switch(
    active: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(suno_generation_active=active),
    )
    if active:
        await suno_generation_guard(None, None)  # type: ignore[arg-type]
    else:
        with pytest.raises(NotFoundException):
            await suno_generation_guard(None, None)  # type: ignore[arg-type]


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
    ("studio", "link", "generation"),
    [(False, True, True), (True, False, True), (True, True, False), (False, False, False)],
    ids=["no-studio", "no-link", "no-generation", "off"],
)
@pytest.mark.parametrize(("method", "path"), REQUESTS, ids=_IDS)
async def test_every_generation_route_is_404_while_off_even_unauthenticated(
    method: str,
    path: str,
    studio: bool,
    link: bool,
    generation: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        _switches(studio=studio, link=link, generation=generation),
    )
    async with AsyncTestClient(app=_app(SYNTHARA_CONFIG)) as client:
        response = await client.request(method, path)

    assert response.status_code == 404


@pytest.mark.parametrize(("method", "path"), REQUESTS, ids=_IDS)
async def test_a_product_without_the_studio_feature_sees_nothing(
    method: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        _switches(studio=True, link=True, generation=True),
    )
    product = replace(SYNTHARA_CONFIG, features=frozenset())
    async with AsyncTestClient(app=_app(product)) as client:
        response = await client.request(method, path)

    assert response.status_code == 404


def _new_routes(app: Litestar) -> list[tuple[str, str, list[str]]]:
    found = []
    for route in app.routes:
        for handler in route.route_handlers:  # type: ignore[union-attr]
            for method in handler.http_methods:
                if method == "OPTIONS" or any(part in route.path for part in _OTHER_CONTENT):
                    continue
                names = [guard.__name__ for guard in handler.resolve_guards()]
                found.append((method, route.path, names))
    return found


def test_the_switches_run_before_any_authentication() -> None:
    app = Litestar(route_handlers=_CONTROLLERS, openapi_config=None)
    routes = _new_routes(app)

    assert len(routes) == len(REQUESTS)
    for method, path, guards in routes:
        auth = "content_auth_guard" if path.startswith("/v1/content/") else "auth_guard"
        assert guards[0] == "studio_feature_guard", (method, path)
        assert "suno_generation_guard" in guards[:-1], (method, path)
        assert guards[-1] == auth, (method, path)


def test_the_route_table_is_exactly_the_documented_endpoints() -> None:
    app = Litestar(route_handlers=_CONTROLLERS, openapi_config=None)

    found = sorted((method, path) for method, path, _ in _new_routes(app) if method != "HEAD")

    assert found == sorted(
        [
            ("POST", "/v1/studio/tracks/{track_id:uuid}/suno-generations"),
            ("GET", "/v1/studio/tracks/{track_id:uuid}/suno-generations"),
            ("GET", "/v1/studio/suno-generations/{generation_id:uuid}"),
            ("POST", "/v1/studio/suno-songs/{song_id:uuid}/keep"),
            ("DELETE", "/v1/studio/suno-songs/{song_id:uuid}"),
            ("GET", "/v1/integrations/suno/account"),
            ("GET", "/v1/integrations/suno/voices"),
        ]
    )


async def test_suno_song_stream_route_is_gone() -> None:
    async with AsyncTestClient(app=_app(SYNTHARA_CONFIG)) as client:
        response = await client.get(f"/v1/content/suno-songs/{_ID}")

    assert response.status_code == 404


def test_the_openapi_schema_builds_with_the_new_shapes() -> None:
    """Two shapes with one name (``SunoSongOut``) would collide in the schema registry."""
    app = Litestar(
        route_handlers=_CONTROLLERS,
        openapi_config=OpenAPIConfig(title="t", version="1"),
    )

    schema = app.openapi_schema.to_schema()

    components = set(schema["components"]["schemas"])
    assert {"SunoGenerationOut", "SunoSongVersionOut", "SunoAccountOut"} <= components
    assert not any("/content/suno-songs/" in path for path in schema["paths"])
    song_properties = schema["components"]["schemas"]["SunoSongVersionOut"]["properties"]
    assert "song_url" in song_properties
    assert "stream_url" not in song_properties
