"""Connecting a Suno account over HTTP (SL-2, SL-11.2): real controller, guards, product
middleware, cookies and database; Suno's authorization server and the Redis flow store faked.

The app is served as ``https://staging.synthara.app`` so the product is resolved as in production
and the ``Secure`` binding cookie travels the way a browser sends it.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest
from litestar import Litestar
from litestar.di import Provide
from litestar.testing import AsyncTestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker  # noqa: TC002
from structlog.testing import capture_logs

from src.api.app import external_provider_error_handler
from src.api.dependencies.common import get_product_config, get_product_id
from src.api.middleware.product import ProductMiddleware
from src.api.routes.integrations_suno import SunoIntegrationController
from src.api.security.jwt import JWTConfig, JWTService
from src.api.services.external_accounts import ExternalAccountService  # noqa: TC001
from src.api.services.suno_library import SunoLibraryService
from src.api.services.suno_link import SUNO_LINK_RETURN_PATH, SunoLinkService
from src.api.services.token_revocation import TokenRevocationService
from src.core.enums import ExternalProvider
from src.core.external_providers import ExternalProviderError
from src.core.suno_scopes import SUNO_LINK_REQUIRED_SCOPES
from src.db.models.external_account import ExternalAccountLink
from src.db.models.studio import StudioUsage
from src.db.models.user import User
from src.db.repositories.external_account import ExternalAccountLinkRepository
from src.integrations.suno.errors import SunoInvalidGrant, SunoUnavailable
from src.integrations.suno.port import SunoSongOptions
from tests.legal_support import make_legal_registry
from tests.library_holds_support import SECRET, bearer
from tests.suno_support import (
    GRANTED_SCOPES,
    FakeSunoClient,
    FakeSunoOAuth,
    InMemorySunoLinkStore,
    link,
    make_accounts,
    make_song,
    token_set,
)
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from httpx import Response

    from tests.library_holds_support import HoldWorld

_HOST = "https://staging.synthara.app"
_APP_URL = "https://staging.synthara.app"
_BASE = "/v1/integrations/suno"
_CALLBACK = f"{_BASE}/callback"
_CODE = "suno-code-DO-NOT-LEAK"


class _Harness:
    def __init__(self, world: HoldWorld) -> None:
        self.sessions: async_sessionmaker[AsyncSession] = world.factory
        self.oauth = FakeSunoOAuth()
        self.suno = FakeSunoClient()
        self.store = InMemorySunoLinkStore()
        self.accounts = make_accounts(
            world.factory,
            self.oauth,
            required_scopes={ExternalProvider.SUNO: SUNO_LINK_REQUIRED_SCOPES},
        )
        self.settings = hermetic_settings(
            debug=False, app_url_synthara=_APP_URL, app_url_vex="https://vex.pics"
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

        def provide_accounts() -> ExternalAccountService:
            return self.accounts

        app = Litestar(
            route_handlers=[SunoIntegrationController],
            middleware=[ProductMiddleware],
            dependencies={
                "session": Provide(provide_session),
                "settings": Provide(lambda: self.settings, sync_to_thread=False),
                "suno_link_service": Provide(provide_link_service, sync_to_thread=False),
                "external_account_service": Provide(provide_accounts, sync_to_thread=False),
                "suno_library_service": Provide(
                    lambda: SunoLibraryService(accounts=self.accounts, suno=self.suno),
                    sync_to_thread=False,
                ),
                "product_config": Provide(get_product_config, sync_to_thread=False),
                "product_id": Provide(get_product_id, sync_to_thread=False),
            },
            exception_handlers={ExternalProviderError: external_provider_error_handler},
        )
        app.state["jwt_service"] = JWTService(JWTConfig(secret_key=SECRET))
        app.state["token_revocation"] = TokenRevocationService(None, max_token_ttl_seconds=0)
        app.state["legal_registry"] = make_legal_registry()
        return app

    @asynccontextmanager
    async def client(self, host: str = _HOST) -> AsyncIterator[AsyncTestClient[Litestar]]:
        async with AsyncTestClient(app=self.app(), base_url=host) as client:
            yield client

    async def row(self, user: User) -> ExternalAccountLink | None:
        async with self.sessions() as session:
            return (
                await session.execute(
                    select(ExternalAccountLink).where(ExternalAccountLink.user_id == user.id)
                )
            ).scalar_one_or_none()


@pytest.fixture(autouse=True)
def _link_switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.api.security.studio.get_settings",
        lambda: SimpleNamespace(studio_enabled=True, suno_link_active=True),
    )


@pytest.fixture
def harness(hold_world: HoldWorld) -> _Harness:
    return _Harness(hold_world)


@pytest.fixture
async def user(hold_world: HoldWorld) -> User:
    return await hold_world.user(product_id="synthara")


def _auth(user: User) -> dict[str, str]:
    return bearer(user.id, product="synthara")


async def _start(
    client: AsyncTestClient[Litestar], user: User, **body: Any
) -> tuple[Response, str]:
    """``POST /authorize``: the response and the ``state`` of the returned URL."""
    response = await client.post(f"{_BASE}/authorize", json=body, headers=_auth(user))
    assert response.status_code == 200, response.text
    query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
    return response, query["state"][0]


async def _return(client: AsyncTestClient[Litestar], **query: str) -> Response:
    """Suno's redirect back: no ``Authorization`` header, only the browser's cookie."""
    return await client.get(_CALLBACK, params=query, follow_redirects=False)


def _fragment(response: Response) -> dict[str, str]:
    assert response.status_code == 302, response.text
    parts = urlsplit(response.headers["location"])
    return {key: values[0] for key, values in parse_qs(parts.fragment).items()}


# ---------------------------------------------------------------------------
# authorize
# ---------------------------------------------------------------------------


async def test_authorize_stores_the_flow_and_binds_it_to_the_browser(
    harness: _Harness, user: User
) -> None:
    async with harness.client() as client:
        response, state = await _start(client, user, return_to="/studio/tracks/7?tab=suno")

    flow = harness.store.flows[state]
    assert (flow.user_id, flow.product_id, flow.return_to) == (
        user.id,
        "synthara",
        "/studio/tracks/7?tab=suno",
    )
    assert harness.store.ttls[state] == harness.settings.oauth_flow_ttl_seconds
    (cookie,) = response.headers.get_list("set-cookie")
    lowered = cookie.lower()
    assert lowered.startswith("apex_oauth_tx=")
    for attribute in ("path=/v1/integrations/suno", "httponly", "secure", "samesite=lax"):
        assert attribute in lowered, attribute
    binding = cookie.split(";")[0].split("=", 1)[1]
    assert binding not in flow.binding_hash  # only its hash is stored
    assert response.headers["cache-control"] == "no-store"
    assert flow.code_verifier not in response.text


async def test_authorize_needs_a_signed_in_user(harness: _Harness) -> None:
    async with harness.client() as client:
        response = await client.post(f"{_BASE}/authorize", json={})

    assert response.status_code == 401
    assert not harness.store.flows


@pytest.mark.parametrize("return_to", ["https://attacker.test", "//attacker.test", "/a#b", "a"])
async def test_authorize_refuses_a_return_to_that_could_leave_the_app(
    harness: _Harness, user: User, return_to: str
) -> None:
    async with harness.client() as client:
        response = await client.post(
            f"{_BASE}/authorize", json={"return_to": return_to}, headers=_auth(user)
        )

    assert (response.status_code, response.json()["error"]) == (400, "invalid_return_to")
    assert not harness.store.flows


async def test_authorize_reports_suno_being_unreachable(harness: _Harness, user: User) -> None:
    harness.oauth.discovery_error = SunoUnavailable()

    async with harness.client() as client:
        response = await client.post(f"{_BASE}/authorize", json={}, headers=_auth(user))

    assert (response.status_code, response.json()["error"]) == (503, "suno_unavailable")
    assert not harness.store.flows


# ---------------------------------------------------------------------------
# callback
# ---------------------------------------------------------------------------


async def test_the_callback_connects_the_account_and_clears_the_binding(
    harness: _Harness, user: User
) -> None:
    async with harness.client() as client:
        _, state = await _start(client, user)
        verifier = harness.store.flows[state].code_verifier
        response = await _return(client, code=_CODE, state=state)

    assert response.headers["location"] == f"{_APP_URL}{SUNO_LINK_RETURN_PATH}#suno=connected"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    (cookie,) = response.headers.get_list("set-cookie")
    assert "max-age=0" in cookie.lower()
    assert "path=/v1/integrations/suno" in cookie.lower()
    assert harness.oauth.exchanges == [(_CODE, verifier)]
    row = await harness.row(user)
    assert row is not None
    assert (row.status, row.scopes, row.product_id) == ("active", GRANTED_SCOPES, "synthara")
    assert harness.oauth.revoked == []  # a grant Apex keeps is not revoked


async def test_the_redirect_goes_back_where_the_flow_asked(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        _, state = await _start(client, user, return_to="/studio/tracks/7?tab=suno")
        response = await _return(client, code=_CODE, state=state)

    assert response.headers["location"] == f"{_APP_URL}/studio/tracks/7?tab=suno#suno=connected"


async def test_neither_the_code_nor_a_token_is_in_the_redirect_or_a_log(
    harness: _Harness, user: User
) -> None:
    harness.oauth.exchange_tokens = token_set(
        access="access-DO-NOT-LEAK", refresh="refresh-DO-NOT-LEAK"
    )

    with capture_logs() as logs:
        async with harness.client() as client:
            _, state = await _start(client, user)
            verifier = harness.store.flows[state].code_verifier
            response = await _return(client, code=_CODE, state=state)

    seen = response.headers["location"] + repr(logs)
    for secret in ("DO-NOT-LEAK", state, verifier):
        assert secret not in seen


@pytest.mark.parametrize(
    "scope",
    [
        "api:v0 library:read download offline_access",
        "api:v0 library:read offline_access",
        "api:v0 download offline_access",
        "api:v0 library:readonly downloads",
        "",
        None,
    ],
    ids=["no-profile", "no-download", "no-library", "look-alikes", "empty", "absent"],
)
async def test_a_grant_without_the_needed_scopes_stores_nothing(
    harness: _Harness, user: User, scope: str | None
) -> None:
    harness.oauth.exchange_tokens = token_set(scope=scope, refresh="refresh-unkept")

    async with harness.client() as client:
        _, state = await _start(client, user)
        response = await _return(client, code=_CODE, state=state)

    assert _fragment(response) == {"suno_error": "suno_scope_denied"}
    assert response.headers.get_list("set-cookie") == []
    assert await harness.row(user) is None
    assert harness.oauth.revoked == ["refresh-unkept"]


async def test_extra_scopes_are_stored_as_returned(harness: _Harness, user: User) -> None:
    granted = "visuals download library:read profile:read something:new"
    harness.oauth.exchange_tokens = token_set(scope=granted)

    async with harness.client() as client:
        _, state = await _start(client, user)
        response = await _return(client, code=_CODE, state=state)

    assert _fragment(response) == {"suno": "connected"}
    row = await harness.row(user)
    assert row is not None
    assert row.scopes == granted


@pytest.mark.parametrize("state", ["not-a-state-we-issued", None], ids=["unknown", "missing"])
async def test_an_unknown_state_is_refused(
    harness: _Harness, user: User, state: str | None
) -> None:
    async with harness.client() as client:
        await _start(client, user)
        query = {"code": _CODE} if state is None else {"code": _CODE, "state": state}
        response = await _return(client, **query)

    assert _fragment(response) == {"suno_error": "invalid_state"}
    assert response.headers["location"] == f"{_APP_URL}/integrations#suno_error=invalid_state"
    assert harness.oauth.exchanges == []
    assert await harness.row(user) is None


async def test_a_state_works_only_once(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        _, state = await _start(client, user)
        first = await _return(client, code=_CODE, state=state)
        client.cookies.clear()
        again = await _return(client, code=_CODE, state=state)

    assert _fragment(first) == {"suno": "connected"}
    assert _fragment(again) == {"suno_error": "invalid_state"}
    assert len(harness.oauth.exchanges) == 1


@pytest.mark.parametrize("cookie", [None, "another-browsers-binding"], ids=["none", "other"])
async def test_the_flow_finishes_only_in_the_browser_that_started_it(
    harness: _Harness, user: User, cookie: str | None
) -> None:
    """Without this, whoever starts a flow could have a victim attach the victim's account."""
    async with harness.client() as client:
        _, state = await _start(client, user, return_to="/somewhere")
        client.cookies.clear()
        if cookie is not None:
            client.cookies.set("apex_oauth_tx", cookie)
        response = await _return(client, code=_CODE, state=state)

    assert _fragment(response) == {"suno_error": "binding_mismatch"}
    # The flow's return_to belongs to the browser that did not come back.
    assert urlsplit(response.headers["location"]).path == SUNO_LINK_RETURN_PATH
    assert harness.oauth.exchanges == []
    assert await harness.row(user) is None


async def test_a_flow_of_another_product_is_refused(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        response, state = await _start(client, user)
    binding = response.headers.get_list("set-cookie")[0].split(";")[0].split("=", 1)[1]

    async with harness.client("https://staging.vex.pics") as other:
        other.cookies.set("apex_oauth_tx", binding)
        answered = await _return(other, code=_CODE, state=state)

    assert _fragment(answered) == {"suno_error": "invalid_state"}
    assert answered.headers["location"].startswith(f"https://vex.pics{SUNO_LINK_RETURN_PATH}#")
    assert await harness.row(user) is None


async def test_a_refusal_at_suno_is_access_denied_and_its_text_is_not_echoed(
    harness: _Harness, user: User
) -> None:
    with capture_logs() as logs:
        async with harness.client() as client:
            _, state = await _start(client, user, return_to="/studio")
            response = await _return(
                client,
                state=state,
                error="access_denied",
                error_description="SECRET_REASON",
            )

    assert response.headers["location"] == f"{_APP_URL}/studio#suno_error=access_denied"
    assert "SECRET_REASON" not in response.headers["location"] + repr(logs)
    assert harness.oauth.exchanges == []


@pytest.mark.parametrize(
    ("provider_error", "redirect_code", "log_level"),
    [
        ("invalid_request", "internal_error", "warning"),
        ("unauthorized_client", "internal_error", "warning"),
        ("access_denied", "access_denied", "info"),
        ("unsupported_response_type", "internal_error", "warning"),
        ("invalid_scope", "internal_error", "warning"),
        ("server_error", "suno_unavailable", "info"),
        ("temporarily_unavailable", "suno_unavailable", "info"),
        ("unknown-provider-value-DO-NOT-LEAK", "internal_error", "warning"),
    ],
)
async def test_authorize_error_maps_to_link_code(
    harness: _Harness,
    user: User,
    provider_error: str,
    redirect_code: str,
    log_level: str,
) -> None:
    with capture_logs() as logs:
        async with harness.client() as client:
            _, state = await _start(client, user, return_to="/studio")
            response = await _return(
                client,
                state=state,
                error=provider_error,
                error_description="PRIVATE_ERROR_DESCRIPTION_DO_NOT_LOG",
            )

    assert _fragment(response) == {"suno_error": redirect_code}
    (refusal,) = [entry for entry in logs if entry["event"] == "suno_link.callback_refused"]
    assert refusal["log_level"] == log_level
    assert refusal["provider_error"] == (
        provider_error
        if provider_error
        in {
            "invalid_request",
            "unauthorized_client",
            "access_denied",
            "unsupported_response_type",
            "invalid_scope",
            "server_error",
            "temporarily_unavailable",
        }
        else "other"
    )
    assert "PRIVATE_ERROR_DESCRIPTION_DO_NOT_LOG" not in repr(logs)
    if provider_error == "unknown-provider-value-DO-NOT-LEAK":
        assert provider_error not in repr(logs)
    assert harness.oauth.exchanges == []


async def test_a_return_without_a_code_is_an_invalid_state(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        _, state = await _start(client, user)
        response = await _return(client, state=state)

    assert _fragment(response) == {"suno_error": "invalid_state"}


@pytest.mark.parametrize("failure", [SunoUnavailable(), SunoInvalidGrant()])
async def test_a_failed_exchange_is_suno_unavailable(
    harness: _Harness, user: User, failure: Exception
) -> None:
    harness.oauth.exchange_error = failure

    async with harness.client() as client:
        _, state = await _start(client, user)
        response = await _return(client, code=_CODE, state=state)

    assert _fragment(response) == {"suno_error": "suno_unavailable"}
    assert await harness.row(user) is None
    assert harness.oauth.revoked == []  # nothing was issued


async def test_an_unexpected_error_still_redirects_and_logs_only_its_type(
    harness: _Harness, user: User
) -> None:
    harness.oauth.exchange_error = RuntimeError("quoting suno-code-DO-NOT-LEAK")

    with capture_logs() as logs:
        async with harness.client() as client:
            _, state = await _start(client, user, return_to="/studio")
            response = await _return(client, code=_CODE, state=state)

    assert response.headers["location"] == f"{_APP_URL}/studio#suno_error=internal_error"
    (failed,) = [entry for entry in logs if entry["event"] == "suno_link.callback_failed"]
    assert failed["exc_type"] == "RuntimeError"
    assert "DO-NOT-LEAK" not in repr(logs)


async def test_an_account_closed_during_the_flow_is_not_linked(
    harness: _Harness, user: User
) -> None:
    harness.oauth.exchange_tokens = token_set(refresh="refresh-unkept")

    async with harness.client() as client:
        _, state = await _start(client, user)
        async with harness.sessions() as session, session.begin():
            await session.execute(update(User).where(User.id == user.id).values(is_active=False))
        response = await _return(client, code=_CODE, state=state)

    assert _fragment(response) == {"suno_error": "account_inactive"}
    assert await harness.row(user) is None
    assert harness.oauth.revoked == ["refresh-unkept"]


async def test_a_deleted_user_is_not_linked(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        _, state = await _start(client, user)
        async with harness.sessions() as session, session.begin():
            await session.execute(text("DELETE FROM users WHERE id = :u"), {"u": user.id})
        response = await _return(client, code=_CODE, state=state)

    assert _fragment(response) == {"suno_error": "account_inactive"}
    assert harness.oauth.revoked == ["refresh-1"]


# ---------------------------------------------------------------------------
# grants Apex does not keep are revoked
# ---------------------------------------------------------------------------


async def _connect(
    client: AsyncTestClient[Litestar], harness: _Harness, user: User, **tokens: Any
) -> Response:
    """One whole flow in which Suno issues ``token_set(**tokens)``."""
    harness.oauth.exchange_tokens = token_set(**tokens)
    _, state = await _start(client, user)
    return await _return(client, code=_CODE, state=state)


async def _stored_refresh(harness: _Harness, user: User) -> str | None:
    row = await harness.row(user)
    grant = None if row is None else harness.accounts.grant_of(row)
    return None if grant is None else grant.refresh_token


def _upsert_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("quoting refresh-new-DO-NOT-LEAK")

    monkeypatch.setattr(ExternalAccountLinkRepository, "upsert", fail)


async def test_a_link_that_cannot_be_stored_has_its_grant_revoked(
    harness: _Harness, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    _upsert_fails(monkeypatch)

    with capture_logs() as logs:
        async with harness.client() as client:
            response = await _connect(client, harness, user, refresh="refresh-new-DO-NOT-LEAK")

    assert _fragment(response) == {"suno_error": "internal_error"}
    assert harness.oauth.revoked == ["refresh-new-DO-NOT-LEAK"]
    assert await harness.row(user) is None
    assert "DO-NOT-LEAK" not in repr(logs)


async def test_connecting_again_stores_the_new_grant_and_revokes_the_old_one(
    harness: _Harness, user: User
) -> None:
    stored_at_revoke: list[str | None] = []

    async def on_revoke(_token: str) -> None:
        stored_at_revoke.append(await _stored_refresh(harness, user))

    harness.oauth.on_revoke = on_revoke

    with capture_logs() as logs:
        async with harness.client() as client:
            await _connect(client, harness, user, refresh="refresh-old-DO-NOT-LEAK")
            response = await _connect(client, harness, user, refresh="refresh-new-DO-NOT-LEAK")

    assert _fragment(response) == {"suno": "connected"}
    assert harness.oauth.revoked == ["refresh-old-DO-NOT-LEAK"]  # never the new one
    assert stored_at_revoke == ["refresh-new-DO-NOT-LEAK"]  # after the commit
    assert await _stored_refresh(harness, user) == "refresh-new-DO-NOT-LEAK"
    assert "DO-NOT-LEAK" not in repr(logs)


@pytest.mark.parametrize(
    ("case", "fragment", "kept", "revoked"),
    [
        ("replaced", {"suno": "connected"}, "refresh-new", "refresh-old"),
        ("scope-denied", {"suno_error": "suno_scope_denied"}, "refresh-old", "refresh-new"),
        ("deactivated", {"suno_error": "account_inactive"}, "refresh-old", "refresh-new"),
        ("not-stored", {"suno_error": "internal_error"}, "refresh-old", "refresh-new"),
    ],
    ids=["replaced", "scope-denied", "deactivated", "not-stored"],
)
async def test_a_failing_revocation_changes_neither_the_redirect_nor_the_stored_link(
    harness: _Harness,
    user: User,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    fragment: dict[str, str],
    kept: str,
    revoked: str,
) -> None:
    """With a link already there: only the grant Apex does not keep is ever revoked."""
    harness.oauth.revoke_error = RuntimeError("suno down")
    scope = "api:v0 offline_access" if case == "scope-denied" else GRANTED_SCOPES

    async with harness.client() as client:
        await _connect(client, harness, user, refresh="refresh-old")
        if case == "deactivated":
            # Deactivated by an admin, who keeps the links. The bearer token still starts a
            # flow here: this app has no revocation store.
            async with harness.sessions() as session, session.begin():
                await session.execute(
                    update(User).where(User.id == user.id).values(is_active=False)
                )
        if case == "not-stored":
            _upsert_fails(monkeypatch)
        response = await _connect(client, harness, user, refresh="refresh-new", scope=scope)

    assert _fragment(response) == fragment
    assert harness.oauth.revoked == [revoked]
    assert await _stored_refresh(harness, user) == kept


# ---------------------------------------------------------------------------
# status and disconnect
# ---------------------------------------------------------------------------


async def test_the_status_of_no_connection(harness: _Harness, user: User) -> None:
    async with harness.client() as client:
        response = await client.get(_BASE, headers=_auth(user))

    assert response.json() == {
        "connected": False,
        "status": None,
        "scopes": None,
        "connected_at": None,
        "can_generate": False,
    }
    assert response.headers["cache-control"] == "no-store"


async def test_the_status_of_a_connection_carries_no_token(harness: _Harness, user: User) -> None:
    await link(harness.accounts, user.id, access="access-DO-NOT-LEAK")

    async with harness.client() as client:
        response = await client.get(_BASE, headers=_auth(user))

    body = response.json()
    assert set(body) == {"connected", "status", "scopes", "connected_at", "can_generate"}
    assert body["can_generate"] is False  # the import scopes do not include credits:spend
    assert (body["connected"], body["status"], body["scopes"]) == (True, "active", GRANTED_SCOPES)
    assert body["connected_at"] is not None
    assert "DO-NOT-LEAK" not in response.text


async def test_legacy_grant_reports_reauth_on_status_and_songs(
    harness: _Harness, user: User
) -> None:
    await link(harness.accounts, user.id, scope="library:read download")
    async with harness.client() as client:
        status = await client.get(_BASE, headers=_auth(user))
        songs = await client.get(f"{_BASE}/songs", headers=_auth(user))
    assert status.json()["status"] == "reauth_required"
    assert songs.status_code == 409
    assert songs.json()["error"] == "suno_reauth_required"


async def test_song_detail_reads_text_and_options_without_an_import_or_text_logs(
    harness: _Harness, user: User
) -> None:
    await link(harness.accounts, user.id)
    song = make_song(
        title="PRIVATE TITLE",
        style="PRIVATE STYLE",
        negative_style="PRIVATE EXCLUDE",
        lyrics="PRIVATE LYRICS",
        options=SunoSongOptions(
            model="v6-wild",
            weirdness=0.63,
            style_influence=0.86,
            variety=1,
            max_mode=True,
        ),
    )
    harness.suno.songs[song.id] = song

    with capture_logs() as logs:
        async with harness.client() as client:
            response = await client.get(f"{_BASE}/songs/{song.id}", headers=_auth(user))

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "id": song.id,
        "title": "PRIVATE TITLE",
        "duration_ms": 20_000,
        "created_at": song.created_at.isoformat().replace("+00:00", "Z"),
        "image_url": song.image_url,
        "has_lyrics": True,
        "style": "PRIVATE STYLE",
        "exclude": "PRIVATE EXCLUDE",
        "lyrics": "PRIVATE LYRICS",
        "options": {
            "model": "v6-wild",
            "weirdness": 0.63,
            "style_influence": 0.86,
            "variety": 1,
        },
        "max_mode": True,
    }
    assert harness.suno.called("get_song") == [{"token": "access-1", "song_id": song.id}]
    assert not harness.suno.called("request_download")
    (event,) = [entry for entry in logs if entry["event"] == "suno.song.read"]
    assert event["song_id"] == song.id
    assert (event["has_lyrics"], event["has_options"]) == (True, True)
    serialized_logs = repr(logs)
    for private in (
        "PRIVATE TITLE",
        "PRIVATE STYLE",
        "PRIVATE EXCLUDE",
        "PRIVATE LYRICS",
        "v6-wild",
    ):
        assert private not in serialized_logs

    async with harness.sessions() as session:
        imports = await session.scalar(
            select(func.count())
            .select_from(StudioUsage)
            .where(
                StudioUsage.user_id == user.id,
                StudioUsage.product_id == "synthara",
                StudioUsage.kind == "suno_import",
            )
        )
    assert imports == 0


async def test_song_detail_refuses_an_unfinished_song(harness: _Harness, user: User) -> None:
    await link(harness.accounts, user.id)
    song = make_song(status="streaming")
    harness.suno.songs[song.id] = song

    async with harness.client() as client:
        response = await client.get(f"{_BASE}/songs/{song.id}", headers=_auth(user))

    assert response.status_code == 409
    assert response.json()["error"] == "suno_song_not_ready"


async def test_disconnect_deletes_the_link_even_when_revocation_fails(
    harness: _Harness, user: User
) -> None:
    harness.oauth.revoke_error = RuntimeError("down")
    await link(harness.accounts, user.id)

    async with harness.client() as client:
        first = await client.delete(_BASE, headers=_auth(user))
        second = await client.delete(_BASE, headers=_auth(user))

    assert (first.status_code, second.status_code) == (204, 204)
    assert harness.oauth.revoked == ["refresh-1"]
    assert await harness.row(user) is None


@pytest.mark.parametrize("method", ["GET", "DELETE"])
async def test_status_and_disconnect_need_a_signed_in_user(harness: _Harness, method: str) -> None:
    async with harness.client() as client:
        response = await client.request(method, _BASE)

    assert response.status_code == 401
