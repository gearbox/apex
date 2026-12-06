"""Spending consent, the account and voices calls, and the artist's default voice (S2b, prompt
§4, §9, §11.2).

Real: the controllers, guards, product middleware, the connect flow, the account service and the
database. Faked: Suno's authorization server, its REST API and the Redis flow store.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.exceptions import HTTPException
from litestar.testing import AsyncTestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # noqa: TC002
from structlog.testing import capture_logs

from src.api.app import (
    external_provider_error_handler,
    http_exception_handler,
    studio_error_handler,
)
from src.api.dependencies.common import get_product_config, get_product_id
from src.api.middleware.product import ProductMiddleware
from src.api.routes.integrations_suno import SunoAccountController, SunoIntegrationController
from src.api.schemas.pagination import decode_suno_cursor, encode_version_number_cursor
from src.api.schemas.studio import ArtistCreate, ArtistPatch
from src.api.security.jwt import JWTConfig, JWTService
from src.api.services.external_accounts import ExternalAccountService  # noqa: TC001
from src.api.services.suno_account import SunoAccountService
from src.api.services.suno_link import SunoLinkService
from src.api.services.token_revocation import TokenRevocationService
from src.core.external_providers import ExternalProviderError
from src.db.models.external_account import ExternalAccountLink
from src.db.models.studio import StudioArtist
from src.integrations.suno.errors import SunoAccessNotEnabled, SunoUnavailable
from src.integrations.suno.port import SunoVoice, VoicePage
from src.studio.errors import StudioError
from src.studio.services.artist import ArtistService
from tests.legal_support import make_legal_registry
from tests.library_holds_support import SECRET, bearer
from tests.suno_support import (
    GRANTED_SCOPES,
    FakeSunoClient,
    FakeSunoOAuth,
    InMemorySunoLinkStore,
    link,
    make_account,
    make_accounts,
    token_set,
)
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from httpx import Response

    from src.db.models.user import User
    from tests.library_holds_support import HoldWorld

_HOST = "https://staging.synthara.app"
_BASE = "/v1/integrations/suno"
_SPEND_SCOPES = f"{GRANTED_SCOPES} credits:spend"
_SYNTHARA = "synthara"


def _on(monkeypatch: pytest.MonkeyPatch, *, generation: bool) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(
            studio_enabled=True, suno_link_active=True, suno_generation_active=generation
        ),
    )


class _Harness:
    def __init__(self, world: HoldWorld, *, generation: bool = True) -> None:
        self.sessions: async_sessionmaker[AsyncSession] = world.factory
        self.oauth = FakeSunoOAuth()
        self.store = InMemorySunoLinkStore()
        self.suno = FakeSunoClient()
        self.accounts = make_accounts(world.factory, self.oauth)
        self.settings = hermetic_settings(
            debug=False,
            app_url_synthara=_HOST,
            suno_generation_enabled=generation,
            suno_link_enabled=generation,
            studio_enabled=generation,
            **(
                {
                    "suno_client_id": "c",
                    "suno_client_secret": "s",
                    "suno_redirect_uri": f"{_HOST}{_BASE}/callback",
                    "suno_download_host_suffixes": "suno-data-uploads.s3.amazonaws.com",
                    "external_token_keys": {"k1": "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="},
                    "external_token_active_key": "k1",
                    "redis_url": "redis://localhost:6379/0",
                }
                if generation
                else {}
            ),
        )

    def app(self) -> Litestar:
        async def provide_session() -> AsyncGenerator[AsyncSession]:
            async with self.sessions() as session:
                yield session
                await session.commit()

        def provide_link_service() -> SunoLinkService:
            return SunoLinkService(
                oauth=self.oauth,
                store=self.store,
                accounts=self.accounts,
                settings=self.settings,
            )

        def provide_account_service() -> SunoAccountService:
            return SunoAccountService(accounts=self.accounts, suno=self.suno)

        def provide_accounts() -> ExternalAccountService:
            return self.accounts

        app = Litestar(
            route_handlers=[SunoIntegrationController, SunoAccountController],
            middleware=[ProductMiddleware],
            dependencies={
                "session": Provide(provide_session),
                "settings": Provide(lambda: self.settings, sync_to_thread=False),
                "suno_link_service": Provide(provide_link_service, sync_to_thread=False),
                "suno_account_service": Provide(provide_account_service, sync_to_thread=False),
                "external_account_service": Provide(provide_accounts, sync_to_thread=False),
                "product_config": Provide(get_product_config, sync_to_thread=False),
                "product_id": Provide(get_product_id, sync_to_thread=False),
            },
            exception_handlers={
                HTTPException: http_exception_handler,
                ExternalProviderError: external_provider_error_handler,
                StudioError: studio_error_handler,
            },
        )
        app.state["jwt_service"] = JWTService(JWTConfig(secret_key=SECRET))
        app.state["token_revocation"] = TokenRevocationService(None, max_token_ttl_seconds=0)
        app.state["legal_registry"] = make_legal_registry()
        return app

    @asynccontextmanager
    async def client(self) -> AsyncIterator[AsyncTestClient[Litestar]]:
        async with AsyncTestClient(app=self.app(), base_url=_HOST) as client:
            yield client

    async def scopes(self, user: User) -> str | None:
        async with self.sessions() as session:
            return (
                await session.execute(
                    select(ExternalAccountLink.scopes).where(ExternalAccountLink.user_id == user.id)
                )
            ).scalar_one_or_none()


@pytest.fixture(autouse=True)
def _switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    _on(monkeypatch, generation=True)


@pytest.fixture
def harness(hold_world: HoldWorld) -> _Harness:
    return _Harness(hold_world)


@pytest.fixture
async def user(hold_world: HoldWorld) -> User:
    return await hold_world.user(product_id=_SYNTHARA)


def _auth(user: User) -> dict[str, str]:
    return bearer(user.id, product=_SYNTHARA)


async def _connect(
    client: AsyncTestClient[Litestar], user: User, **body: Any
) -> tuple[Response, dict[str, str]]:
    """``authorize`` then the callback: the callback's response and its fragment."""
    started = await client.post(f"{_BASE}/authorize", json=body, headers=_auth(user))
    assert started.status_code == 200, started.text
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    response = await client.get(
        f"{_BASE}/callback", params={"code": "c", "state": state}, follow_redirects=False
    )
    assert response.status_code == 302, response.text
    parts = urlsplit(response.headers["location"])
    return response, {key: values[0] for key, values in parse_qs(parts.fragment).items()}


async def _status(client: AsyncTestClient[Litestar], user: User) -> dict[str, Any]:
    return (await client.get(_BASE, headers=_auth(user))).json()


# ---------------------------------------------------------------------------
# consent (§4, SG-8)
# ---------------------------------------------------------------------------


async def test_a_plain_connection_asks_only_for_the_import_scopes(
    harness: _Harness, user: User
) -> None:
    harness.oauth.exchange_tokens = token_set(scope=GRANTED_SCOPES)

    async with harness.client() as client:
        _, fragment = await _connect(client, user)
        status = await _status(client, user)

    assert harness.oauth.requested_scopes == [None]  # the configured SUNO_SCOPES
    assert "credits:spend" not in harness.settings.suno_scopes
    assert fragment == {"suno": "connected"}
    assert status["can_generate"] is False


async def test_generate_asks_for_spending_on_top_of_the_import_scopes(
    harness: _Harness, user: User
) -> None:
    harness.oauth.exchange_tokens = token_set(scope=_SPEND_SCOPES)

    async with harness.client() as client:
        _, fragment = await _connect(client, user, generate=True)
        status = await _status(client, user)

    assert harness.oauth.requested_scopes == [
        "api:v0 library:read download offline_access profile:read credits:spend"
    ]
    assert fragment == {"suno": "connected"}
    assert status["can_generate"] is True
    assert harness.oauth.revoked == []


async def test_declining_only_spending_still_connects_and_says_so(
    harness: _Harness, user: User
) -> None:
    await link(harness.accounts, user.id, refresh="refresh-old")
    harness.oauth.revoked.clear()
    harness.oauth.exchange_tokens = token_set(refresh="refresh-new", scope=GRANTED_SCOPES)

    with capture_logs() as logs:
        async with harness.client() as client:
            _, fragment = await _connect(client, user, generate=True)
            status = await _status(client, user)

    assert fragment == {"suno": "connected", "suno_generate": "denied"}
    assert status["connected"] is True
    assert status["can_generate"] is False
    assert await harness.scopes(user) == GRANTED_SCOPES  # stored
    # Only the replaced grant is revoked, as on every re-link; the new one is never refused.
    assert harness.oauth.revoked == ["refresh-old"]
    assert [e for e in logs if e["event"] == "suno_link.generate_denied"]


async def test_declining_spending_on_a_first_connection_revokes_nothing(
    harness: _Harness, user: User
) -> None:
    harness.oauth.exchange_tokens = token_set(scope=GRANTED_SCOPES)

    async with harness.client() as client:
        _, fragment = await _connect(client, user, generate=True)

    assert fragment == {"suno": "connected", "suno_generate": "denied"}
    assert harness.oauth.revoked == []


async def test_a_grant_without_the_import_scopes_is_still_refused(
    harness: _Harness, user: User
) -> None:
    harness.oauth.exchange_tokens = token_set(scope="credits:spend offline_access")

    async with harness.client() as client:
        _, fragment = await _connect(client, user, generate=True)

    assert fragment == {"suno_error": "suno_scope_denied"}
    assert await harness.scopes(user) is None
    assert harness.oauth.revoked == ["refresh-1"]


async def test_asking_to_generate_while_it_is_off_is_not_found(
    hold_world: HoldWorld, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    _on(monkeypatch, generation=False)
    harness = _Harness(hold_world, generation=False)

    async with harness.client() as client:
        refused = await client.post(
            f"{_BASE}/authorize", json={"generate": True}, headers=_auth(user)
        )
        plain = await client.post(f"{_BASE}/authorize", json={}, headers=_auth(user))

    assert refused.status_code == 404
    assert plain.status_code == 200
    assert len(harness.store.flows) == 1  # only the plain one


async def test_a_flow_stored_before_this_release_decodes_as_a_plain_one() -> None:
    from msgspec import json as msgjson

    from src.api.services.oauth.models import SunoLinkFlow

    old = msgjson.encode(
        {
            "user_id": str(uuid4()),
            "product_id": _SYNTHARA,
            "code_verifier": "v",
            "binding_hash": "h",
            "return_to": None,
        }
    )

    assert msgjson.decode(old, type=SunoLinkFlow).generate is False


# ---------------------------------------------------------------------------
# the account and voices (§9, SG-7)
# ---------------------------------------------------------------------------


async def test_the_account_shows_credits_and_what_the_connection_can_do(
    harness: _Harness, user: User
) -> None:
    await link(harness.accounts, user.id, scope=_SPEND_SCOPES)

    async with harness.client() as client:
        response = await client.get(f"{_BASE}/account", headers=_auth(user))

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "plan_name": "Pro Plan",
        "credits_remaining": 2480,
        "download_credits_remaining": 16,
        "monthly_limit": 2500,
        "allowed_models": ["v6-mini", "v6", "v6-wild"],
        "can": {
            "generate_custom": True,
            "advanced_controls": True,
            "voices": True,
            "download": True,
        },
    }


async def test_generating_needs_both_the_feature_and_the_spending_grant(
    harness: _Harness, user: User
) -> None:
    await link(harness.accounts, user.id, scope=GRANTED_SCOPES)

    async with harness.client() as client:
        without_scope = (await client.get(f"{_BASE}/account", headers=_auth(user))).json()
        await link(harness.accounts, user.id, scope=_SPEND_SCOPES)
        harness.suno.account = make_account(features=frozenset({"audio.download"}))
        without_features = (await client.get(f"{_BASE}/account", headers=_auth(user))).json()

    assert without_scope["can"]["generate_custom"] is False
    assert without_features["can"] == {
        "generate_custom": False,
        "advanced_controls": False,
        "voices": False,
        "download": True,
    }


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (SunoAccessNotEnabled(), 403, "suno_access_not_enabled"),
        (SunoUnavailable(), 503, "suno_unavailable"),
    ],
)
async def test_an_account_read_failure_is_mapped(
    harness: _Harness, user: User, failure: Exception, status: int, code: str
) -> None:
    await link(harness.accounts, user.id)
    harness.suno.errors["get_account"] = failure

    async with harness.client() as client:
        response = await client.get(f"{_BASE}/account", headers=_auth(user))

    assert (response.status_code, response.json()["error"]) == (status, code)


@pytest.mark.parametrize("path", ["/account", "/voices"])
async def test_without_a_connection_the_account_reads_say_so(
    harness: _Harness, user: User, path: str
) -> None:
    async with harness.client() as client:
        response = await client.get(f"{_BASE}{path}", headers=_auth(user))

    assert (response.status_code, response.json()["error"]) == (409, "suno_not_connected")


async def test_voices_are_passed_through_with_a_wrapped_cursor_and_never_logged(
    harness: _Harness, user: User
) -> None:
    await link(harness.accounts, user.id)
    harness.suno.voice_pages = [
        VoicePage(
            items=(
                SunoVoice(
                    id="voice-1",
                    name="Evening Alto DO-NOT-LOG",
                    image_url="https://cdn.suno.example/v.jpeg",
                    is_owned=True,
                ),
            ),
            next_cursor="suno-next",
        ),
        VoicePage(items=(), next_cursor=None),
    ]

    with capture_logs() as logs:
        async with harness.client() as client:
            first = await client.get(
                f"{_BASE}/voices",
                params={"collection": "loved", "limit": 5, "query": "alto"},
                headers=_auth(user),
            )
            cursor = first.json()["next_cursor"]
            second = await client.get(
                f"{_BASE}/voices", params={"cursor": cursor}, headers=_auth(user)
            )

    assert first.status_code == 200, first.text
    assert first.headers["cache-control"] == "no-store"
    assert first.json()["items"] == [
        {
            "id": "voice-1",
            "name": "Evening Alto DO-NOT-LOG",
            "image_url": "https://cdn.suno.example/v.jpeg",
            "is_owned": True,
        }
    ]
    assert decode_suno_cursor(cursor) == "suno-next"
    assert second.json() == {"items": [], "next_cursor": None}
    first_call, second_call = harness.suno.called("list_voices")
    assert (first_call["collection"], first_call["limit"], first_call["query"]) == (
        "loved",
        5,
        "alto",
    )
    assert (second_call["collection"], second_call["cursor"], second_call["query"]) == (
        "own",
        "suno-next",
        None,
    )
    assert "DO-NOT-LOG" not in json.dumps(logs, default=str)


@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 51},
        {"collection": "public"},
        {"query": ""},
        {"query": "q" * 201},
    ],
    ids=["limit-0", "limit-51", "collection", "empty-query", "long-query"],
)
async def test_voice_parameters_are_bounded(
    harness: _Harness, user: User, params: dict[str, Any]
) -> None:
    await link(harness.accounts, user.id)

    async with harness.client() as client:
        response = await client.get(f"{_BASE}/voices", params=params, headers=_auth(user))

    assert response.status_code == 400, response.text
    assert harness.suno.called("list_voices") == []


async def test_a_cursor_apex_did_not_issue_is_refused(harness: _Harness, user: User) -> None:
    await link(harness.accounts, user.id)

    async with harness.client() as client:
        response = await client.get(
            f"{_BASE}/voices",
            params={"cursor": encode_version_number_cursor(3)},
            headers=_auth(user),
        )

    assert (response.status_code, response.json()["error"]) == (400, "invalid_cursor")
    assert harness.suno.called("list_voices") == []


# ---------------------------------------------------------------------------
# the artist's default voice (SG-3)
# ---------------------------------------------------------------------------


async def test_an_artist_stores_changes_and_clears_a_default_voice(
    hold_world: HoldWorld, user: User
) -> None:
    async with hold_world.factory() as session:
        service = ArtistService(session)
        created = await service.create(
            user.id,
            _SYNTHARA,
            ArtistCreate(name=f"V {uuid4().hex[:8]}", suno_voice_id="voice-1"),
        )
        renamed = await service.patch(created.id, user.id, _SYNTHARA, ArtistPatch(persona="quiet"))
        changed = await service.patch(
            created.id, user.id, _SYNTHARA, ArtistPatch(suno_voice_id="voice-2")
        )
        cleared = await service.patch(
            created.id, user.id, _SYNTHARA, ArtistPatch(suno_voice_id=None)
        )
        await session.commit()

    assert created.suno_voice_id == "voice-1"
    assert renamed.suno_voice_id == "voice-1"  # an absent field is left alone
    assert changed.suno_voice_id == "voice-2"
    assert cleared.suno_voice_id is None
    async with hold_world.factory() as session:
        row = await session.get_one(StudioArtist, created.id)
    assert row.suno_voice_id is None


@pytest.mark.parametrize("voice", ["v" * 65, "voice id", "voice\n", "", "v_1", "../x"])
def test_a_voice_id_of_the_wrong_shape_never_decodes(voice: str) -> None:
    import msgspec

    for request_type in (ArtistCreate, ArtistPatch):
        body = msgspec.json.encode({"name": "a", "suno_voice_id": voice})
        with pytest.raises(msgspec.ValidationError, match="suno_voice_id"):
            msgspec.json.decode(body, type=request_type)
