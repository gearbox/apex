"""Suno's OAuth server as the client sees it: discovery, authorize URL, tokens, revoke (SL-2)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from structlog.testing import capture_logs

from src.core.external_providers import ProviderInvalidGrantError
from src.integrations.suno.errors import SunoInvalidGrant, SunoUnavailable
from src.integrations.suno.oauth import METADATA_TTL_S, SunoOAuthClient
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    from collections.abc import Callable

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "suno"
_METADATA = json.loads((_FIXTURES / "authorization_server_metadata.json").read_text())
_METADATA_URL = (
    "https://studio-api-prod.suno.com/.well-known/oauth-authorization-server/api/v2/external/oauth"
)
_REDIRECT = "https://staging.synthara.app/v1/integrations/suno/callback"
_RESOURCE = "https://api.suno.com/mcp"
_SCOPES = "api:v0 library:read download offline_access"
_NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
_CLIENT_ID = "client-id-123"
_CLIENT_SECRET = "client-secret-DO-NOT-LOG"
_PRIVATE = (
    _CLIENT_SECRET,
    "access-DO-NOT-LOG",
    "refresh-DO-NOT-LOG",
    "code-DO-NOT-LOG",
    "verifier-DO-NOT-LOG",
)


def _tokens(**overrides: Any) -> dict[str, Any]:
    body = {
        "access_token": "access-DO-NOT-LOG",
        "refresh_token": "refresh-DO-NOT-LOG",
        "expires_in": 900,
        "scope": "api:v0 library:read download offline_access visuals",
        "token_type": "Bearer",
    }
    body.update(overrides)
    return {key: value for key, value in body.items() if value is not None}


class _Server:
    def __init__(
        self,
        *,
        token: Callable[[httpx.Request], httpx.Response] | None = None,
        metadata: Callable[[httpx.Request], httpx.Response] | None = None,
        revoke: Callable[[httpx.Request], httpx.Response] | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.clock = 1_000.0
        self._token = token or (lambda _r: httpx.Response(200, json=_tokens()))
        self._metadata = metadata or (lambda _r: httpx.Response(200, json=_METADATA))
        self._revoke = revoke or (lambda _r: httpx.Response(200))
        self.client = SunoOAuthClient(
            build_suno_http_client(timeout_s=5, transport=httpx.MockTransport(self._answer)),
            client_id=_CLIENT_ID,
            client_secret=_CLIENT_SECRET,
            redirect_uri=_REDIRECT,
            metadata_url=_METADATA_URL,
            resource=_RESOURCE,
            scopes=_SCOPES,
            monotonic=lambda: self.clock,
            now=lambda: _NOW,
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == _METADATA_URL:
            return self._metadata(request)
        if str(request.url) == _METADATA["token_endpoint"]:
            return self._token(request)
        if str(request.url) == _METADATA["revocation_endpoint"]:
            return self._revoke(request)
        return httpx.Response(404)

    def discoveries(self) -> int:
        return sum(str(r.url) == _METADATA_URL for r in self.requests)


def _form(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


def _basic() -> str:
    return "Basic " + base64.b64encode(f"{_CLIENT_ID}:{_CLIENT_SECRET}".encode()).decode()


async def test_the_authorize_url_carries_pkce_the_scopes_and_the_resource() -> None:
    url = await _Server().client.authorization_url(state="st-1", code_challenge="ch-1")

    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == _METADATA["authorization_endpoint"]
    assert {key: values[0] for key, values in parse_qs(parts.query).items()} == {
        "response_type": "code",
        "client_id": _CLIENT_ID,
        "redirect_uri": _REDIRECT,
        "scope": _SCOPES,
        "state": "st-1",
        "code_challenge": "ch-1",
        "code_challenge_method": "S256",
        "resource": _RESOURCE,
    }
    assert _CLIENT_SECRET not in url


async def test_exchange_authenticates_with_client_secret_basic() -> None:
    server = _Server()

    tokens = await server.client.exchange("code-DO-NOT-LOG", "verifier-DO-NOT-LOG")

    request = server.requests[-1]
    assert request.method == "POST"
    assert request.headers["authorization"] == _basic()
    assert _form(request) == {
        "grant_type": "authorization_code",
        "code": "code-DO-NOT-LOG",
        "redirect_uri": _REDIRECT,
        "code_verifier": "verifier-DO-NOT-LOG",
        "resource": _RESOURCE,
    }
    assert tokens.access == "access-DO-NOT-LOG"
    assert tokens.refresh == "refresh-DO-NOT-LOG"
    assert tokens.expires_at == _NOW + timedelta(seconds=900)
    assert tokens.scope == "api:v0 library:read download offline_access visuals"
    assert "DO-NOT-LOG" not in repr(tokens)


async def test_refresh_sends_the_token_and_the_resource() -> None:
    server = _Server()

    await server.client.refresh("refresh-DO-NOT-LOG")

    assert _form(server.requests[-1]) == {
        "grant_type": "refresh_token",
        "refresh_token": "refresh-DO-NOT-LOG",
        "resource": _RESOURCE,
    }


async def test_a_refresh_answer_without_a_scope_has_none() -> None:
    server = _Server(token=lambda _r: httpx.Response(200, json=_tokens(scope=None)))

    assert (await server.client.refresh("r")).scope is None


async def test_invalid_grant_is_its_own_error() -> None:
    server = _Server(
        token=lambda _r: httpx.Response(400, json={"error": "invalid_grant"}),
    )

    with pytest.raises(SunoInvalidGrant) as caught:
        await server.client.refresh("r")

    assert isinstance(caught.value, ProviderInvalidGrantError)


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(400, json={"error": "invalid_client"}),
        httpx.Response(401, json={"error": "invalid_client"}),
        httpx.Response(500, json={"error": "invalid_grant"}),
        httpx.Response(503, content=b"upstream"),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=_tokens(refresh_token=None)),
        httpx.Response(200, json=_tokens(expires_in=None)),
        httpx.Response(200, json=_tokens(expires_in=0)),
        httpx.Response(200, json=_tokens(expires_in=10**30)),
        httpx.Response(200, json=_tokens(expires_in="900")),
        httpx.Response(200, json=_tokens(access_token="")),
        httpx.Response(302, headers={"Location": "https://elsewhere.example/token"}),
    ],
)
async def test_any_other_token_answer_is_unavailable(answer: httpx.Response) -> None:
    server = _Server(token=lambda _r: answer)

    with capture_logs() as logs, pytest.raises(SunoUnavailable) as caught:
        await server.client.refresh("refresh-DO-NOT-LOG")

    assert type(caught.value) is SunoUnavailable
    text = json.dumps(logs, default=str) + str(caught.value)
    assert not [private for private in _PRIVATE if private in text]
    assert not [r for r in server.requests if r.url.host == "elsewhere.example"]


async def test_a_transport_failure_is_unavailable() -> None:
    def explode(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    with pytest.raises(SunoUnavailable) as caught:
        await _Server(token=explode).client.refresh("r")

    assert caught.value.__suppress_context__


async def test_successful_calls_log_no_secret() -> None:
    server = _Server()

    with capture_logs() as logs:
        await server.client.exchange("code-DO-NOT-LOG", "verifier-DO-NOT-LOG")
        await server.client.refresh("refresh-DO-NOT-LOG")
        await server.client.revoke("refresh-DO-NOT-LOG")

    text = json.dumps(logs, default=str)
    assert not [private for private in _PRIVATE if private in text]
    assert [e["operation"] for e in logs if e["event"] == "suno.oauth"] == [
        "discovery",
        "exchange",
        "refresh",
        "revoke",
    ]


async def test_discovery_is_lazy_and_cached_for_a_day() -> None:
    server = _Server()
    assert server.requests == []  # constructing makes no call

    await server.client.refresh("r")
    server.clock += METADATA_TTL_S - 1
    await server.client.refresh("r")
    assert server.discoveries() == 1

    server.clock += 1
    await server.client.refresh("r")
    assert server.discoveries() == 2


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(200, content=b"<html/>"),
        httpx.Response(200, json={**_METADATA, "code_challenge_methods_supported": ["plain"]}),
        httpx.Response(200, json={**_METADATA, "token_endpoint": "http://suno.example/token"}),
        httpx.Response(200, json={**_METADATA, "authorization_endpoint": "/relative"}),
        httpx.Response(
            200, json={k: v for k, v in _METADATA.items() if k != "revocation_endpoint"}
        ),
    ],
    ids=["500", "not-json", "no-s256", "http-token", "relative", "no-revocation"],
)
async def test_unusable_metadata_is_unavailable_and_not_cached(answer: httpx.Response) -> None:
    server = _Server(metadata=lambda _r: answer)

    for _ in range(2):
        with pytest.raises(SunoUnavailable):
            await server.client.authorization_url(state="s", code_challenge="c")

    assert server.discoveries() == 2
    assert len(server.requests) == 2  # nothing went to an endpoint it named


async def test_revoke_posts_the_refresh_token_with_basic_auth() -> None:
    server = _Server()

    await server.client.revoke("refresh-DO-NOT-LOG")

    request = server.requests[-1]
    assert str(request.url) == _METADATA["revocation_endpoint"]
    assert request.headers["authorization"] == _basic()
    assert _form(request) == {"token": "refresh-DO-NOT-LOG", "token_type_hint": "refresh_token"}


@pytest.mark.parametrize("failure", ["status", "transport", "discovery"])
async def test_revoke_never_raises(failure: str) -> None:
    def explode(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    server = _Server(
        revoke=explode if failure == "transport" else (lambda _r: httpx.Response(400)),
        metadata=(lambda _r: httpx.Response(500)) if failure == "discovery" else None,
    )

    with capture_logs() as logs:
        await server.client.revoke("refresh-DO-NOT-LOG")

    assert "DO-NOT-LOG" not in json.dumps(logs, default=str)
