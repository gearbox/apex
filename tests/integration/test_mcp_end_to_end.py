"""MCP end to end: the real app over real PostgreSQL, from the first 401 to a tool call.

The app runs in the test's event loop (``httpx.ASGITransport``), so it shares ``db_session``.
Only the request session, the settings, the JWT keys, the legal documents, the rate limiter's
storage and the Redis behind pending requests and codes are the test's own.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import httpx2
import pytest
import pytest_asyncio
from limits.aio.storage import MemoryStorage
from litestar.di import Provide
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import ContentBlock, TextContent
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from src.api.dependencies.common import dependencies
from src.api.dependencies.mcp import McpTokenVerifier
from src.api.middleware import rate_limit
from src.api.schemas.studio import (
    ArtistCreate,
    MemoryCreate,
    ProjectProfilePut,
    TrackReleaseCreate,
)
from src.api.security.jwt import JWTConfig, JWTService
from src.api.security.mcp import MCP_VERIFIER_STATE_KEY
from src.api.services.mcp.catalog import StudioCatalogService
from src.api.services.token_revocation import TokenRevocationService
from src.core.config import Settings
from src.core.enums import Product, StudioReleaseDestination, StudioReleaseKind
from src.core.product_registry import PRODUCT_REGISTRY, SYNTHARA_CONFIG, VEX_CONFIG
from src.db.models.user import User
from src.db.repositories.user import UserRepository
from src.studio.services.memory import MemoryService
from src.studio.services.track_release import TrackReleaseService
from tests.integration.pg_locks import wait_for_row_lock_waiter
from tests.legal_support import current_legal_digest, make_legal_registry
from tests.mcp_support import ISSUER, RESOURCE, FakeStoreRedis, no_revocation
from tests.oauth_server_fakes import CHALLENGE, CLAUDE_CALLBACK, VERIFIER
from tests.revocation_support import FakeRedis
from tests.studio_support import make_lyrics, make_plan
from tests.studio_world import StudioWorld

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Callable

APP_URL: Final = "https://app.synthara.app"
VEX_ISSUER: Final = "https://api.vex.pics"
STATE: Final = "client-state-91"
PRM_URL: Final = f"{ISSUER}/.well-known/oauth-protected-resource/mcp"
CHALLENGE_HEADER: Final = f'Bearer resource_metadata="{PRM_URL}", scope="studio:read"'
_JWT_SECRET: Final = "integration-mcp-secret-key-32-bytes-long"


def _text_content(content: ContentBlock) -> str:
    if not isinstance(content, TextContent):
        raise TypeError(f"Expected text content, got {type(content).__name__}")
    return content.text


@dataclass
class Apex:
    """A built app and what a test needs to drive it."""

    app: Any
    jwt: JWTService
    store: FakeStoreRedis

    @asynccontextmanager
    async def http(self, base_url: str = ISSUER) -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url=base_url,
        ) as client:
            yield client

    def signed_in(self, user: User) -> dict[str, str]:
        """The headers of this user's browser session."""
        token, _ = self.jwt.create_access_token(
            user.id,
            product_id=user.product_id,
            legal_digest=current_legal_digest(user.product_id),
        )
        return {"Authorization": f"Bearer {token}"}


class _RevocationProbe(TokenRevocationService):
    """Let auth_guard pass, then optionally report revocation at the handler recheck."""

    def __init__(self, *, revoked_on_call: int | None) -> None:
        super().__init__(None, max_token_ttl_seconds=0)
        self.revoked_on_call = revoked_on_call
        self.calls = 0

    async def is_revoked(self, payload: Any) -> bool:
        del payload
        self.calls += 1
        return self.calls == self.revoked_on_call

    async def get_current_epoch(self, user_id: Any) -> None:
        del user_id
        return


class _PassGuardThenCheck(TokenRevocationService):
    """Force auth_guard through once, then delegate to the real epoch checker."""

    def __init__(self, redis: FakeRedis) -> None:
        super().__init__(redis, max_token_ttl_seconds=3600)  # type: ignore[arg-type]
        self.calls = 0

    async def is_revoked(self, payload: Any) -> bool:
        self.calls += 1
        return False if self.calls == 1 else await super().is_revoked(payload)


BuildApex = "Callable[..., Apex]"


@pytest.fixture
def build_apex(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Apex]:
    """Build the real app with MCP settings; keyword arguments override them."""

    def build(**overrides: Any) -> Apex:
        revocation = overrides.pop("_revocation_service", None) or no_revocation()
        settings = Settings(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            **{
                "mcp_enabled": True,
                "api_public_url_vex": VEX_ISSUER,
                "api_public_url_synthara": ISSUER,
                "app_url_synthara": APP_URL,
                "redis_url": "redis://unused:6379/0",
                **overrides,
            },
        )
        store = FakeStoreRedis()

        async def provide_session() -> AsyncGenerator[AsyncSession]:
            # What get_db_session does: commit on success, roll back on failure.
            try:
                yield db_session
            except Exception:
                await db_session.rollback()
                raise
            await db_session.commit()

        @asynccontextmanager
        async def session_scope() -> AsyncIterator[AsyncSession]:
            yield db_session

        module = importlib.import_module("src.api.app")
        monkeypatch.setattr(module, "configure_logging", lambda _settings: None)
        monkeypatch.setattr(module, "get_settings", lambda: settings)
        monkeypatch.setattr(
            module,
            "dependencies",
            {
                **dependencies,
                "session": Provide(provide_session),
                "settings": Provide(lambda: settings, sync_to_thread=False),
                "token_revocation_service": Provide(lambda: revocation, sync_to_thread=False),
            },
        )
        monkeypatch.setattr("src.api.middleware.rate_limit._limiter_storage", MemoryStorage())
        monkeypatch.setattr("src.api.dependencies.mcp.get_operational_redis_client", lambda: store)

        app = module.create_app()
        jwt = JWTService(JWTConfig(secret_key=_JWT_SECRET))
        app.state["jwt_service"] = jwt
        app.state["token_revocation"] = revocation
        app.state["legal_registry"] = make_legal_registry()
        app.state[MCP_VERIFIER_STATE_KEY] = McpTokenVerifier(
            settings=settings, revocation=revocation, session_scope=session_scope
        )
        return Apex(app=app, jwt=jwt, store=store)

    return build


async def _studio(
    session: AsyncSession,
    user: User,
    make_library_project: Any,
    *,
    artists: int,
    tracks: int,
) -> None:
    """One studio project with this many tracks, and this many artists."""
    project = await make_library_project(user=user, product_id=user.product_id)
    world = StudioWorld(
        session=session, user=user, library_project=project, product_id=user.product_id
    )
    await world.enable()
    for number in range(tracks):
        await world.new_track(f"Track {number}")
    for _ in range(artists):
        await world.artists.create(
            user.id, user.product_id, ArtistCreate(name=f"Nova {uuid4().hex}")
        )


async def _register(http: httpx.AsyncClient, name: str = "Claude") -> str:
    response = await http.post(
        "/oauth/register", json={"client_name": name, "redirect_uris": [CLAUDE_CALLBACK]}
    )
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    client_id: str = response.json()["client_id"]
    return client_id


def _authorize_params(client_id: str) -> dict[str, str]:
    return {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": CLAUDE_CALLBACK,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
        "scope": "studio:read",
        "state": STATE,
    }


def _query(url: str) -> dict[str, str]:
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}


async def _ask(http: httpx.AsyncClient, client_id: str) -> str:
    """Start an authorization; returns the pending request's id."""
    response = await http.get("/oauth/authorize", params=_authorize_params(client_id))
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(f"{APP_URL}/connect/authorize?request=")
    return _query(location)["request"]


async def _decide(
    http: httpx.AsyncClient, request_id: str, headers: dict[str, str], decision: str
) -> httpx.Response:
    return await http.post(
        f"/v1/mcp/authorization-requests/{request_id}/decision",
        json={"decision": decision},
        headers=headers,
    )


async def _connect(apex: Apex, http: httpx.AsyncClient, user: User) -> tuple[str, dict[str, Any]]:
    """Register, ask, approve and exchange; returns the client id and the token answer."""
    client_id = await _register(http)
    request_id = await _ask(http, client_id)
    decided = await _decide(http, request_id, apex.signed_in(user), "approve")
    assert decided.status_code == 200, decided.text
    answer = _query(decided.json()["redirect_to"])
    assert (answer["state"], answer["iss"]) == (STATE, ISSUER)
    response = await http.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": answer["code"],
            "redirect_uri": CLAUDE_CALLBACK,
            "code_verifier": VERIFIER,
            "resource": RESOURCE,
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    return client_id, response.json()


@pytest_asyncio.fixture
async def synthara_user(make_user: Any) -> User:
    user: User = await make_user(
        email=f"mcp-{uuid4().hex[:12]}@example.com", display_name="Nova", product_id="synthara"
    )
    return user


# -- the whole flow ----------------------------------------------------------


async def test_a_client_connects_and_calls_get_account(
    build_apex: Callable[..., Apex],
    db_session: AsyncSession,
    synthara_user: User,
    make_user: Any,
    make_library_project: Any,
) -> None:
    await _studio(db_session, synthara_user, make_library_project, artists=1, tracks=2)
    # The same person on vex is another account: none of it may be counted.
    vex_user = await make_user(email=synthara_user.email, product_id="vex")
    await _studio(db_session, vex_user, make_library_project, artists=2, tracks=3)
    await db_session.commit()
    apex = build_apex()

    async with apex.http() as http:
        # Discovery, as a client does it: the 401 names the metadata, which names the server.
        probe = await http.post("/mcp", json={})
        assert probe.status_code == 401
        assert probe.headers["www-authenticate"] == CHALLENGE_HEADER
        resource = (await http.get(PRM_URL)).json()
        assert resource == {
            "resource": RESOURCE,
            "authorization_servers": [ISSUER],
            "scopes_supported": ["studio:read"],
            "bearer_methods_supported": ["header"],
            "resource_name": "Synthara",
        }
        server = (await http.get(f"{ISSUER}/.well-known/oauth-authorization-server")).json()
        assert server["issuer"] == ISSUER
        assert server["registration_endpoint"] == f"{ISSUER}/oauth/register"
        assert server["code_challenge_methods_supported"] == ["S256"]

        _, tokens = await _connect(apex, http, synthara_user)

    assert tokens["token_type"] == "Bearer"
    assert tokens["scope"] == "studio:read"
    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=apex.app),
            base_url=ISSUER,
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        ) as transport,
        Client(streamable_http_client(RESOURCE, http_client=transport)) as client,
    ):
        assert client.protocol_version == "2026-07-28"
        listed = await client.list_tools()
        tools_by_name = {tool.name: tool for tool in listed.tools}
        result = await client.call_tool("get_account", {})

    assert list(tools_by_name) == ["get_account"]
    tool = tools_by_name["get_account"]
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True
    assert tool.output_schema is not None
    assert {"display_name", "product_id", "artists", "projects", "tracks"} <= set(
        tool.output_schema["properties"]
    )
    assert not result.is_error, result.content
    assert result.structured_content == {
        "display_name": "Nova",
        "product_id": "synthara",
        "artists": 1,
        "projects": 1,
        "tracks": 2,
    }


async def test_the_catalog_is_listed(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    apex = build_apex(studio_enabled=True)
    async with apex.http() as http:
        _, tokens = await _connect(apex, http, synthara_user)

    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=apex.app),
            base_url=ISSUER,
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        ) as transport,
        Client(streamable_http_client(RESOURCE, http_client=transport)) as client,
    ):
        listed = await client.list_tools()

    tools_by_name = {tool.name: tool for tool in listed.tools}
    assert set(tools_by_name) == {
        "get_account",
        "list_artists",
        "get_artist",
        "list_artist_memories",
        "list_projects",
        "get_project",
        "list_tracks",
        "get_track",
        "list_releases",
        "search_studio",
    }
    for tool in tools_by_name.values():
        assert tool.annotations is not None and tool.annotations.read_only_hint is True
        assert tool.output_schema is not None
    track_output_schema = tools_by_name["get_track"].output_schema
    assert track_output_schema is not None
    schema_defs = track_output_schema["$defs"]
    analysis_properties = schema_defs["AnalysisSection"]["properties"]
    analysis_section_schema = analysis_properties["sections"]["items"]
    if "$ref" in analysis_section_schema:
        section_schema_name = analysis_section_schema["$ref"].rsplit("/", 1)[-1]
        analysis_section_schema = schema_defs[section_schema_name]
    assert {"start_ms", "end_ms", "label"} <= set(analysis_section_schema["properties"])
    artists_schema = tools_by_name["list_artists"].input_schema["properties"]
    assert (artists_schema["limit"]["minimum"], artists_schema["limit"]["maximum"]) == (1, 50)
    memory_schema = tools_by_name["list_artist_memories"].input_schema["properties"]
    assert "query" in memory_schema, memory_schema
    memory_query_schema = next(
        branch for branch in memory_schema["query"]["anyOf"] if branch.get("type") == "string"
    )
    assert (memory_query_schema["minLength"], memory_query_schema["maxLength"]) == (1, 100)
    track_list_schema = tools_by_name["list_tracks"].input_schema["properties"]
    track_query_schema = next(
        branch for branch in track_list_schema["query"]["anyOf"] if branch.get("type") == "string"
    )
    assert (track_query_schema["minLength"], track_query_schema["maxLength"]) == (1, 100)
    search_schema = tools_by_name["search_studio"].input_schema["properties"]
    assert (search_schema["query"]["minLength"], search_schema["query"]["maxLength"]) == (2, 100)
    search_kinds_schema = (
        search_schema["kinds"].get("items") or search_schema["kinds"]["anyOf"][0]["items"]
    )
    assert search_kinds_schema["enum"] == [
        "artist",
        "project",
        "track",
        "memory",
        "lyrics",
    ]
    search_kinds_array_schema = next(
        branch for branch in search_schema["kinds"]["anyOf"] if branch.get("type") == "array"
    )
    assert (
        search_kinds_array_schema["minLength"],
        search_kinds_array_schema["maxLength"],
    ) == (1, 5)
    assert (search_schema["limit"]["minimum"], search_schema["limit"]["maximum"]) == (1, 20)
    project_schema = tools_by_name["list_projects"].input_schema["properties"]
    release_kind_schema = (
        project_schema["release_kind"].get("enum")
        or project_schema["release_kind"]["anyOf"][0]["enum"]
    )
    assert release_kind_schema == ["single", "ep", "album"]
    track_schema = tools_by_name["get_track"].input_schema["properties"]
    include_schema = (
        track_schema["include"].get("items") or track_schema["include"]["anyOf"][0]["items"]
    )
    assert include_schema["enum"] == [
        "plan",
        "lyrics",
        "audio",
        "suno",
        "analysis",
        "releases",
        "release_kit",
    ]
    include_array_schema = next(
        branch for branch in track_schema["include"]["anyOf"] if branch.get("type") == "array"
    )
    assert (include_array_schema["minLength"], include_array_schema["maxLength"]) == (1, 7)


async def test_without_studio_only_get_account_is_listed(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    apex = build_apex(studio_enabled=False)
    async with apex.http() as http:
        _, tokens = await _connect(apex, http, synthara_user)

    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=apex.app),
            base_url=ISSUER,
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        ) as transport,
        Client(streamable_http_client(RESOURCE, http_client=transport)) as client,
    ):
        listed = await client.list_tools()

    assert [tool.name for tool in listed.tools] == ["get_account"]


async def test_a_client_reads_the_whole_catalog(
    build_apex: Callable[..., Apex],
    db_session: AsyncSession,
    synthara_user: User,
    make_library_project: Any,
) -> None:
    library_project = await make_library_project(
        user=synthara_user, product_id=synthara_user.product_id
    )
    world = StudioWorld(
        session=db_session,
        user=synthara_user,
        library_project=library_project,
        product_id=synthara_user.product_id,
    )
    first_artist = await world.artists.create(
        synthara_user.id,
        synthara_user.product_id,
        ArtistCreate(name="CatalogNeedle", persona="night singer"),
    )
    second_artist = await world.artists.create(
        synthara_user.id,
        synthara_user.product_id,
        ArtistCreate(name="CatalogNeedle Guest"),
    )
    await world.enable(artist_id=first_artist.id)
    await world.projects.upsert_profile(
        library_project.id,
        synthara_user.id,
        synthara_user.product_id,
        ProjectProfilePut(
            release_kind=StudioReleaseKind.SINGLE,
            artist_id=first_artist.id,
            concept="CatalogNeedle project concept",
        ),
    )
    track_id = await world.new_track("CatalogNeedle song")
    plan_document = make_plan(title="CatalogNeedle song", idea="private plan idea")
    plan, _ = await world.plan(track_id, plan_document)
    await world.lyrics(
        track_id,
        make_lyrics((plan_document.sections[0].id, ["CatalogNeedle lyric"])),
        plan.version.id,
    )
    memory = await MemoryService(db_session).create(
        first_artist.id,
        synthara_user.id,
        synthara_user.product_id,
        MemoryCreate(title="CatalogNeedle memory", body="a quiet night"),
    )
    assert memory.status == "active"
    releases = TrackReleaseService(db_session)
    await releases.create(
        track_id,
        synthara_user.id,
        synthara_user.product_id,
        TrackReleaseCreate(
            destination=StudioReleaseDestination.SPOTIFY,
            url="https://example.com/catalog-spotify",
            released_on=date(2026, 12, 1),
        ),
    )
    await releases.create(
        track_id,
        synthara_user.id,
        synthara_user.product_id,
        TrackReleaseCreate(
            destination=StudioReleaseDestination.BANDCAMP,
            url="https://example.com/catalog-bandcamp",
            released_on=date(2025, 6, 1),
        ),
    )
    await releases.create(
        track_id,
        synthara_user.id,
        synthara_user.product_id,
        TrackReleaseCreate(
            destination=StudioReleaseDestination.OFFLINE,
            label="Local archive",
        ),
    )
    await db_session.commit()

    apex = build_apex(studio_enabled=True)
    async with apex.http() as http:
        _, tokens = await _connect(apex, http, synthara_user)

    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=apex.app),
            base_url=ISSUER,
            headers={"Authorization": f"Bearer {tokens['access_token']}"},
        ) as transport,
        Client(streamable_http_client(RESOURCE, http_client=transport)) as client,
    ):
        artist_page = await client.call_tool("list_artists", {"limit": 1})
        assert artist_page.structured_content is not None
        first_page = artist_page.structured_content
        assert first_page["has_more"] is True
        next_page = await client.call_tool(
            "list_artists", {"limit": 1, "cursor": first_page["next_cursor"]}
        )
        assert next_page.structured_content is not None
        artist = await client.call_tool("get_artist", {"artist_id": str(first_artist.id)})
        memories = await client.call_tool(
            "list_artist_memories", {"artist_id": str(first_artist.id), "query": "CatalogNeedle"}
        )
        projects = await client.call_tool("list_projects", {"artist_id": str(first_artist.id)})
        project = await client.call_tool("get_project", {"project_id": str(library_project.id)})
        tracks = await client.call_tool("list_tracks", {"project_id": str(library_project.id)})
        release_page = await client.call_tool(
            "list_releases", {"track_id": str(track_id), "limit": 2}
        )
        release_next = await client.call_tool(
            "list_releases",
            {
                "track_id": str(track_id),
                "limit": 2,
                "cursor": release_page.structured_content["next_cursor"],
            },
        )
        release_by_project = await client.call_tool(
            "list_releases", {"project_id": str(library_project.id)}
        )
        release_by_artist = await client.call_tool(
            "list_releases", {"artist_id": str(first_artist.id)}
        )
        release_by_destination = await client.call_tool(
            "list_releases", {"destination": "bandcamp"}
        )
        release_combined = await client.call_tool(
            "list_releases",
            {
                "track_id": str(track_id),
                "project_id": str(library_project.id),
                "artist_id": str(first_artist.id),
                "destination": "spotify",
            },
        )
        release_foreign = await client.call_tool("list_releases", {"track_id": str(uuid4())})
        release_bad_cursor = await client.call_tool(
            "list_releases",
            {
                "track_id": str(track_id),
                "cursor": release_page.structured_content["next_cursor"],
                "destination": "spotify",
            },
        )
        track = await client.call_tool(
            "get_track", {"track_id": str(track_id), "include": ["plan", "lyrics"]}
        )
        track_default = await client.call_tool("get_track", {"track_id": str(track_id)})
        track_lyrics = await client.call_tool(
            "get_track", {"track_id": str(track_id), "include": ["lyrics", "lyrics"]}
        )
        search = await client.call_tool(
            "search_studio", {"query": "CatalogNeedle", "kinds": ["artist", "memory"]}
        )
        search_all = await client.call_tool("search_studio", {"query": "CatalogNeedle"})
        search_duplicate_kinds = await client.call_tool(
            "search_studio",
            {"query": "CatalogNeedle Guest", "kinds": ["artist", "artist"]},
        )
        account = await client.call_tool("get_account", {})

    results = {
        "artist_page": artist_page,
        "next_page": next_page,
        "artist": artist,
        "memories": memories,
        "projects": projects,
        "project": project,
        "tracks": tracks,
        "release_page": release_page,
        "release_next": release_next,
        "release_by_project": release_by_project,
        "release_by_artist": release_by_artist,
        "release_by_destination": release_by_destination,
        "release_combined": release_combined,
        "release_foreign": release_foreign,
        "track": track,
        "track_default": track_default,
        "track_lyrics": track_lyrics,
        "search": search,
        "search_all": search_all,
        "search_duplicate_kinds": search_duplicate_kinds,
        "account": account,
    }
    assert not any(result.is_error for result in results.values()), {
        name: _text_content(result.content[0])
        for name, result in results.items()
        if result.is_error
    }
    assert {item["id"] for item in first_page["items"] + next_page.structured_content["items"]} == {
        str(first_artist.id),
        str(second_artist.id),
    }
    assert artist.structured_content["persona"] == "night singer"
    assert memories.structured_content["items"][0]["title"] == "CatalogNeedle memory"
    assert projects.structured_content["items"][0]["name"] == library_project.name
    assert project.structured_content["tracks"][0]["id"] == str(track_id)
    assert tracks.structured_content["items"][0]["id"] == str(track_id)
    assert tracks.structured_content["items"][0]["release_count"] == 3
    assert [item["released_on"] for item in release_page.structured_content["items"]] == [
        "2026-12-01",
        "2025-06-01",
    ]
    assert release_page.structured_content["has_more"] is True
    assert release_next.structured_content["items"][0]["released_on"] is None
    assert len(release_by_project.structured_content["items"]) == 3
    assert len(release_by_artist.structured_content["items"]) == 3
    assert release_by_destination.structured_content["items"][0]["destination"] == "bandcamp"
    assert len(release_combined.structured_content["items"]) == 1
    assert release_foreign.structured_content["items"] == []
    _assert_tool_error_envelope(release_bad_cursor, "invalid_cursor")
    assert track.structured_content["plan"]["content"]["idea"] == "private plan idea"
    assert track.structured_content["included"] == ["plan", "lyrics"]
    assert track_default.structured_content["included"] == [
        "plan",
        "lyrics",
        "audio",
        "releases",
        "release_kit",
    ]
    assert track_lyrics.structured_content["included"] == ["lyrics"]
    assert track_lyrics.structured_content["lyrics"] is not None
    assert track_lyrics.structured_content["plan"] is None
    assert track_lyrics.structured_content["audio"] is None
    assert search.structured_content["hits"]
    assert {hit["kind"] for hit in search_all.structured_content["hits"]} == {
        "artist",
        "project",
        "track",
        "memory",
        "lyrics",
    }
    assert [hit["kind"] for hit in search_duplicate_kinds.structured_content["hits"]] == ["artist"]
    assert account.structured_content["product_id"] == "synthara"


async def test_empty_arrays_are_refused_before_dispatch(
    build_apex: Callable[..., Apex],
    db_session: AsyncSession,
    synthara_user: User,
    make_library_project: Any,
) -> None:
    library_project = await make_library_project(
        user=synthara_user, product_id=synthara_user.product_id
    )
    world = StudioWorld(
        session=db_session,
        user=synthara_user,
        library_project=library_project,
        product_id=synthara_user.product_id,
    )
    await world.enable()
    track_id = await world.new_track("Empty array validation")
    await db_session.commit()
    apex = build_apex(studio_enabled=True)

    async with _connected_client(apex, synthara_user) as client:
        search = await client.call_tool("search_studio", {"query": "validation", "kinds": []})
        track = await client.call_tool("get_track", {"track_id": str(track_id), "include": []})

    for result, path in ((search, "/arguments/kinds"), (track, "/arguments/include")):
        assert result.is_error is True
        assert result.structured_content is None
        error = json.loads(_text_content(result.content[0]))
        assert error["error"] == "Invalid tool arguments"
        assert any(item["path"] == path for item in error["errors"]), error


async def test_list_arguments_reach_the_tool(
    build_apex: Callable[..., Apex],
    db_session: AsyncSession,
    synthara_user: User,
    make_library_project: Any,
) -> None:
    library_project = await make_library_project(
        user=synthara_user, product_id=synthara_user.product_id
    )
    world = StudioWorld(
        session=db_session,
        user=synthara_user,
        library_project=library_project,
        product_id=synthara_user.product_id,
    )
    artist = await world.artists.create(
        synthara_user.id,
        synthara_user.product_id,
        ArtistCreate(name="BoundaryNeedle artist"),
    )
    await world.enable(artist_id=artist.id)
    await world.projects.upsert_profile(
        library_project.id,
        synthara_user.id,
        synthara_user.product_id,
        ProjectProfilePut(
            release_kind=StudioReleaseKind.SINGLE,
            artist_id=artist.id,
            concept="BoundaryNeedle project",
        ),
    )
    track_id = await world.new_track("BoundaryNeedle track")
    plan_document = make_plan(title="BoundaryNeedle plan")
    plan, _ = await world.plan(track_id, plan_document)
    await world.lyrics(
        track_id,
        make_lyrics((plan_document.sections[0].id, ["BoundaryNeedle lyric"])),
        plan.version.id,
    )
    await MemoryService(db_session).create(
        artist.id,
        synthara_user.id,
        synthara_user.product_id,
        MemoryCreate(title="BoundaryNeedle memory", body="A remembered phrase."),
    )
    await db_session.commit()
    apex = build_apex(studio_enabled=True)

    async with _connected_client(apex, synthara_user) as client:
        all_kinds = await client.call_tool("search_studio", {"query": "BoundaryNeedle"})
        default_sections = await client.call_tool("get_track", {"track_id": str(track_id)})
        seven_sections = await client.call_tool(
            "get_track",
            {
                "track_id": str(track_id),
                "include": [
                    "plan",
                    "lyrics",
                    "audio",
                    "suno",
                    "analysis",
                    "releases",
                    "release_kit",
                ],
            },
        )
        lyrics_only = await client.call_tool(
            "get_track", {"track_id": str(track_id), "include": ["lyrics"]}
        )
        duplicate_sections = await client.call_tool(
            "get_track", {"track_id": str(track_id), "include": ["lyrics", "lyrics"]}
        )
        duplicate_kinds = await client.call_tool(
            "search_studio", {"query": "BoundaryNeedle", "kinds": ["artist", "artist"]}
        )

    for result in (
        all_kinds,
        default_sections,
        seven_sections,
        lyrics_only,
        duplicate_sections,
        duplicate_kinds,
    ):
        assert not result.is_error, result.content
    assert {hit["kind"] for hit in all_kinds.structured_content["hits"]} == {
        "artist",
        "project",
        "track",
        "memory",
        "lyrics",
    }
    assert default_sections.structured_content["included"] == [
        "plan",
        "lyrics",
        "audio",
        "releases",
        "release_kit",
    ]
    assert seven_sections.structured_content["included"] == [
        "plan",
        "lyrics",
        "audio",
        "suno",
        "analysis",
        "releases",
        "release_kit",
    ]
    assert lyrics_only.structured_content["included"] == ["lyrics"]
    assert duplicate_sections.structured_content["included"] == ["lyrics"]
    assert [hit["kind"] for hit in duplicate_kinds.structured_content["hits"]] == ["artist"]


@pytest.mark.parametrize(
    ("tool_name", "arguments", "path"),
    [
        ("list_artists", {"limit": 0}, "/arguments/limit"),
        ("list_artists", {"limit": 51}, "/arguments/limit"),
        ("list_artists", {"limit": "many"}, "/arguments/limit"),
        ("search_studio", {"query": "x"}, "/arguments/query"),
        ("list_artists", {"cursor": "x" * 4097}, "/arguments/cursor"),
        ("get_artist", {"artist_id": "not-a-uuid"}, "/arguments/artist_id"),
        ("get_artist", {}, "/arguments/artist_id"),
        (
            "get_track",
            {
                "track_id": "00000000-0000-4000-8000-000000000001",
                "include": [
                    "plan",
                    "lyrics",
                    "audio",
                    "releases",
                    "suno",
                    "analysis",
                    "release_kit",
                    "plan",
                ],
            },
            "/arguments/include",
        ),
        ("list_projects", {"release_kind": "compilation"}, "/arguments/release_kind"),
        ("list_artists", {"nope": 1}, "/arguments"),
    ],
)
async def test_argument_errors_have_one_shape(
    build_apex: Callable[..., Apex],
    db_session: AsyncSession,
    synthara_user: User,
    tool_name: str,
    arguments: dict[str, Any],
    path: str,
) -> None:
    await db_session.commit()
    apex = build_apex(studio_enabled=True)

    async with _connected_client(apex, synthara_user) as client:
        result = await client.call_tool(tool_name, arguments)

    assert result.is_error is True
    assert result.structured_content is None
    text = _text_content(result.content[0])
    error = json.loads(text)
    assert error["error"] == "Invalid tool arguments"
    assert any(item["path"] == path for item in error["errors"]), error
    assert "/_mcp/" not in text


async def test_blank_list_query_is_a_tool_error(
    build_apex: Callable[..., Apex], db_session: AsyncSession, synthara_user: User
) -> None:
    await db_session.commit()
    apex = build_apex(studio_enabled=True)

    async with _connected_client(apex, synthara_user) as client:
        result = await client.call_tool("list_tracks", {"query": "   "})

    _assert_tool_error_envelope(result, "bad_request")


@pytest.mark.parametrize(
    "path",
    [
        "/_mcp/account",
        "/_mcp/list_artists",
        "/_mcp/get_artist",
        "/_mcp/list_artist_memories",
        "/_mcp/list_projects",
        "/_mcp/get_project",
        "/_mcp/list_tracks",
        "/_mcp/get_track",
        "/_mcp/search_studio",
    ],
)
async def test_the_tool_route_cannot_be_called_over_http(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession, path: str
) -> None:
    await db_session.commit()
    apex = build_apex(studio_enabled=True)

    async with apex.http() as http:
        response = await http.get(path, headers=apex.signed_in(synthara_user))

    assert response.status_code == 403, response.text


# -- the challenge -----------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
async def test_the_unauthenticated_probe_gets_the_challenge_whatever_its_version(
    build_apex: Callable[..., Apex], method: str
) -> None:
    async with build_apex().http() as http:
        response = await http.request(
            method, "/mcp", headers={"MCP-Protocol-Version": "2025-11-25"}
        )

    assert response.status_code == 401, response.text
    assert response.headers["www-authenticate"] == CHALLENGE_HEADER


@pytest.mark.parametrize(
    "authorization", ["Bearer mcp_at_unknown", "Basic dXNlcjpwdw==", "Bearer "]
)
async def test_a_bad_token_is_named_in_the_challenge(
    build_apex: Callable[..., Apex], authorization: str
) -> None:
    async with build_apex().http() as http:
        response = await http.post("/mcp", json={}, headers={"Authorization": authorization})

    expected = CHALLENGE_HEADER
    if authorization == "Bearer mcp_at_unknown":
        expected += ', error="invalid_token"'
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == expected


async def test_a_revoked_or_refresh_token_does_not_open_mcp(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    apex = build_apex()

    async with apex.http() as http:
        client_id, tokens = await _connect(apex, http, synthara_user)
        with_refresh = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['refresh_token']}"}
        )
        revoked = await http.post(
            "/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": client_id}
        )
        after = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )

    assert with_refresh.status_code == 401
    assert (revoked.status_code, revoked.content) == (200, b"")
    assert after.status_code == 401
    assert after.headers["www-authenticate"].endswith('error="invalid_token"')


# -- OAuth answers -----------------------------------------------------------


async def test_configured_browser_origin_can_preflight_and_read_mcp_challenge(
    build_apex: Callable[..., Apex],
) -> None:
    origin = "https://playground.example"
    apex = build_apex(mcp_allowed_origins=[origin])
    request_headers = {
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization, content-type, mcp-protocol-version",
    }

    async with apex.http() as http:
        preflight = await http.options("/mcp", headers=request_headers)
        unauthorized = await http.post("/mcp", json={}, headers={"Origin": origin})
        unrelated = await http.options("/v1/mcp/connections", headers=request_headers)
        unrelated_oauth = await http.options("/oauth/authorize", headers=request_headers)
        unrelated_api = await http.options("/v1/auth/login", headers=request_headers)
        product_origin = await http.options(
            "/v1/auth/login",
            headers={
                "Origin": "https://synthara.app",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
    async with apex.http("https://other.example") as foreign_http:
        foreign_host = await foreign_http.post("/mcp", json={}, headers={"Origin": origin})

    assert preflight.status_code == 204, preflight.text
    assert preflight.headers["access-control-allow-origin"] == origin
    assert preflight.headers["access-control-allow-methods"] == "POST"
    assert preflight.headers["access-control-allow-headers"] == (
        "authorization, content-type, mcp-protocol-version"
    )
    assert preflight.headers["access-control-max-age"] == "600"
    assert unauthorized.status_code == 401, unauthorized.text
    assert unauthorized.headers["access-control-allow-origin"] == origin
    assert "www-authenticate" in unauthorized.headers["access-control-expose-headers"].lower()
    assert "access-control-allow-credentials" not in unauthorized.headers
    assert "origin" in unauthorized.headers["vary"].lower()
    assert unrelated.status_code == 400
    assert unrelated_oauth.status_code == 400
    assert unrelated_api.status_code == 400
    assert foreign_host.status_code == 404
    assert "access-control-allow-origin" not in foreign_host.headers
    assert product_origin.status_code == 204
    assert product_origin.headers["access-control-allow-origin"] == "https://synthara.app"


@pytest.mark.parametrize(
    ("path", "kwargs", "status", "error"),
    [
        ("/oauth/token", {"data": {"grant_type": "password"}}, 400, "unsupported_grant_type"),
        (
            "/oauth/token",
            {"data": {"grant_type": "refresh_token", "client_id": "x", "refresh_token": "y"}},
            401,
            "invalid_client",
        ),
        ("/oauth/token", {"json": {"grant_type": "refresh_token"}}, 400, "invalid_request"),
        (
            "/oauth/token",
            {
                "content": b"grant_type=refresh_token&client_id=a%00&refresh_token=y",
                "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            },
            400,
            "invalid_request",
        ),
        (
            "/oauth/token",
            {
                "content": b"grant_type=refresh_token&grant_type=authorization_code",
                "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            },
            400,
            "invalid_request",
        ),
        ("/oauth/revoke", {"data": {"client_id": "x"}}, 400, "invalid_request"),
        (
            "/oauth/register",
            {
                "json": {
                    "redirect_uris": [CLAUDE_CALLBACK],
                    "token_endpoint_auth_method": "client_secret_post",
                }
            },
            400,
            "invalid_client_metadata",
        ),
        (
            "/oauth/register",
            {"json": {"redirect_uris": ["http://evil.example/cb"]}},
            400,
            "invalid_redirect_uri",
        ),
    ],
)
async def test_oauth_refusals_have_the_rfc_shape(
    build_apex: Callable[..., Apex],
    path: str,
    kwargs: dict[str, Any],
    status: int,
    error: str,
) -> None:
    async with build_apex().http() as http:
        response = await http.post(path, **kwargs)

    assert response.status_code == status, response.text
    assert set(response.json()) == {"error", "error_description"}
    assert response.json()["error"] == error
    assert response.headers["cache-control"] == "no-store"


async def test_register_backstop_reopens_after_a_client_is_authorized(
    build_apex: Callable[..., Apex],
    synthara_user: User,
    db_session: AsyncSession,
) -> None:
    await db_session.commit()
    apex = build_apex(mcp_max_unused_clients=2)

    async with apex.http() as http:
        first = await _register(http, "Client one")
        second = await _register(http, "Client two")
        refused = await http.post(
            "/oauth/register",
            json={"client_name": "Client three", "redirect_uris": [CLAUDE_CALLBACK]},
        )
        request_id = await _ask(http, first)
        decision = await _decide(http, request_id, apex.signed_in(synthara_user), "approve")
        code = _query(decision.json()["redirect_to"])["code"]
        exchanged = await http.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": first,
                "code": code,
                "redirect_uri": CLAUDE_CALLBACK,
                "code_verifier": VERIFIER,
                "resource": RESOURCE,
            },
        )
        allowed_again = await http.post(
            "/oauth/register",
            json={"client_name": "Client three", "redirect_uris": [CLAUDE_CALLBACK]},
        )

    assert second
    assert refused.status_code == 503
    assert refused.json() == {
        "error": "temporarily_unavailable",
        "error_description": "Registration is temporarily unavailable.",
    }
    assert refused.headers["retry-after"] == "3600"
    assert refused.headers["cache-control"] == "no-store"
    assert exchanged.status_code == 200, exchanged.text
    assert allowed_again.status_code == 201, allowed_again.text


async def test_authorize_never_sends_an_error_to_an_unchecked_uri(
    build_apex: Callable[..., Apex],
) -> None:
    async with build_apex().http() as http:
        client_id = await _register(http)
        unknown = await http.get("/oauth/authorize", params=_authorize_params("mcpc_nobody"))
        foreign_uri = await http.get(
            "/oauth/authorize",
            params={**_authorize_params(client_id), "redirect_uri": "https://evil.example/cb"},
        )
        repeated = await http.get(f"/oauth/authorize?client_id={client_id}&client_id={client_id}")
        bad_scope = await http.get(
            "/oauth/authorize", params={**_authorize_params(client_id), "scope": "admin"}
        )

    consent = f"{APP_URL}/connect/authorize?error="
    assert unknown.headers["location"] == f"{consent}invalid_client"
    assert foreign_uri.headers["location"] == f"{consent}invalid_redirect_uri"
    assert repeated.headers["location"] == f"{consent}invalid_request"
    assert bad_scope.headers["location"].startswith(f"{CLAUDE_CALLBACK}?")
    assert _query(bad_scope.headers["location"]) == {
        "error": "invalid_scope",
        "state": STATE,
        "iss": ISSUER,
    }


# -- consent and connections -------------------------------------------------


async def test_approval_after_termination_is_refused(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    user_id, product_id = synthara_user.id, synthara_user.product_id
    revocation = _RevocationProbe(revoked_on_call=2)
    apex = build_apex(_revocation_service=revocation)

    async with apex.http() as http:
        client_id = await _register(http)
        request_id = await _ask(http, client_id)
        refused = await _decide(http, request_id, apex.signed_in(synthara_user), "approve")

        assert refused.status_code == 401, refused.text
        assert f"mcp:authz:{request_id}" in apex.store.data
        assert not [key for key in apex.store.data if key.startswith("mcp:code:")]

        # A new sign-in can approve the still-pending request.
        revocation.revoked_on_call = None
        revocation.calls = 0
        token, _ = apex.jwt.create_access_token(
            user_id, product_id=product_id, legal_digest=current_legal_digest(product_id)
        )
        approved = await _decide(http, request_id, {"Authorization": f"Bearer {token}"}, "approve")

    assert approved.status_code == 200, approved.text
    assert f"mcp:authz:{request_id}" not in apex.store.data
    assert [key for key in apex.store.data if key.startswith("mcp:code:")]


async def test_deny_needs_no_recheck(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    revocation = _RevocationProbe(revoked_on_call=2)
    apex = build_apex(_revocation_service=revocation)

    async with apex.http() as http:
        client_id = await _register(http)
        request_id = await _ask(http, client_id)
        denied = await _decide(http, request_id, apex.signed_in(synthara_user), "deny")

    assert denied.status_code == 200, denied.text
    assert _query(denied.json()["redirect_to"])["error"] == "access_denied"
    assert revocation.calls == 1  # only auth_guard ran; deny does not take the recheck lock


async def test_decision_waits_for_a_concurrent_termination(
    build_apex: Callable[..., Apex], db_engine: Any
) -> None:
    user_id = uuid4()
    user = User(
        id=user_id,
        email=f"mcp-lock-{user_id.hex}@example.com",
        password_hash="x",
        is_active=True,
        product_id="synthara",
    )
    async with AsyncSession(bind=db_engine, expire_on_commit=False) as seed:
        seed.add(user)
        await seed.commit()

    redis = FakeRedis()
    probe = _PassGuardThenCheck(redis)
    apex = build_apex(_revocation_service=probe)
    try:
        async with apex.http() as http:
            client_id = await _register(http)
            request_id = await _ask(http, client_id)
            async with AsyncSession(bind=db_engine, expire_on_commit=False) as holder:
                await UserRepository(holder).lock_user_for_session_change(user_id)
                task = asyncio.create_task(
                    _decide(http, request_id, apex.signed_in(user), "approve")
                )
                await wait_for_row_lock_waiter(db_engine, relation="users")
                assert not task.done()
                await probe.revoke_user_sessions(user_id)
                await holder.commit()
                refused = await asyncio.wait_for(task, timeout=5)

        assert refused.status_code == 401, refused.text
        assert f"mcp:authz:{request_id}" in apex.store.data
        assert not [key for key in apex.store.data if key.startswith("mcp:code:")]
        assert probe.calls == 2
    finally:
        async with AsyncSession(bind=db_engine, expire_on_commit=False) as cleanup:
            await cleanup.delete(user)
            await cleanup.commit()


async def test_a_request_is_described_and_decided_once(
    build_apex: Callable[..., Apex], synthara_user: User, db_session: AsyncSession
) -> None:
    await db_session.commit()
    apex = build_apex()
    headers = apex.signed_in(synthara_user)

    async with apex.http() as http:
        client_id = await _register(http, "Claude")
        request_id = await _ask(http, client_id)
        url = f"/v1/mcp/authorization-requests/{request_id}"
        anonymous = await http.get(url)
        described = await http.get(url, headers=headers)
        malformed = await _decide(http, request_id, headers, "maybe")
        denied = await _decide(http, request_id, headers, "deny")
        again = await _decide(http, request_id, headers, "approve")
        gone = await http.get(url, headers=headers)

    assert anonymous.status_code == 401
    assert (malformed.status_code, malformed.json()["error"]) == (400, "bad_request")
    body = described.json()
    assert body["client"] == {
        "name": "Claude",
        "verified": True,
        "verified_name": "Claude",
        "redirect": {"kind": "web", "host": "claude.ai"},
    }
    assert body["scopes"] == ["studio:read"]
    assert denied.status_code == 200, denied.text
    location = denied.json()["redirect_to"]
    assert location.startswith(f"{CLAUDE_CALLBACK}?")
    assert _query(location) == {"error": "access_denied", "state": STATE, "iss": ISSUER}
    for response in (again, gone):
        assert response.status_code == 404
        assert response.json()["error"] == "mcp_request_not_found"


async def test_connections_are_the_owners_to_see_and_to_end(
    build_apex: Callable[..., Apex],
    synthara_user: User,
    make_user: Any,
    db_session: AsyncSession,
) -> None:
    other = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="synthara")
    await db_session.commit()
    apex = build_apex()
    # Built up front: a refused request rolls the shared session back, expiring the users.
    owner, stranger = apex.signed_in(synthara_user), apex.signed_in(other)

    async with apex.http() as http:
        _, tokens = await _connect(apex, http, synthara_user)
        mine = (await http.get("/v1/mcp/connections", headers=owner)).json()
        theirs = (await http.get("/v1/mcp/connections", headers=stranger)).json()
        url = f"/v1/mcp/connections/{mine[0]['grant_id']}"
        foreign = await http.delete(url, headers=stranger)
        still = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        ended = await http.delete(url, headers=owner)
        repeated = await http.delete(url, headers=owner)
        after = await http.post(
            "/mcp", json={}, headers={"Authorization": f"Bearer {tokens['access_token']}"}
        )
        left = (await http.get("/v1/mcp/connections", headers=owner)).json()

    assert theirs == []
    (connection,) = mine
    assert connection["client"]["verified_name"] == "Claude"
    assert connection["scopes"] == ["studio:read"]
    assert connection["connected_at"] == connection["last_used_at"]
    assert foreign.status_code == 404
    assert foreign.json()["error"] == "mcp_connection_not_found"
    assert still.status_code != 401
    assert ended.status_code == 204
    assert repeated.status_code == 404
    assert after.status_code == 401
    assert left == []


async def test_the_decision_is_behind_the_legal_gate(
    build_apex: Callable[..., Apex], make_user: Any, db_session: AsyncSession
) -> None:
    user = await make_user(email=f"mcp-{uuid4().hex[:12]}@example.com", product_id="vex")
    await db_session.commit()
    apex = build_apex()
    registry = make_legal_registry()
    assert registry.required_digest(VEX_CONFIG, today=datetime.now(UTC).date()) is not None
    stale, _ = apex.jwt.create_access_token(user.id, product_id="vex")

    async with apex.http(VEX_ISSUER) as http:
        response = await _decide(http, "any", {"Authorization": f"Bearer {stale}"}, "approve")

    assert response.status_code == 428, response.text
    assert response.json()["error"] == "legal_acceptance_required"


# -- not served ----------------------------------------------------------------


_SURFACE: Final = [
    ("GET", "/mcp"),
    ("POST", "/mcp"),
    ("GET", "/.well-known/oauth-protected-resource/mcp"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("POST", "/oauth/register"),
    ("GET", "/oauth/authorize"),
    ("POST", "/oauth/token"),
    ("POST", "/oauth/revoke"),
    ("GET", "/v1/mcp/authorization-requests/abc"),
    ("POST", "/v1/mcp/authorization-requests/abc/decision"),
    ("GET", "/v1/mcp/connections"),
    ("DELETE", "/v1/mcp/connections/00000000-0000-0000-0000-000000000000"),
]


@pytest.mark.parametrize(
    ("case", "base_url"),
    [
        ("mcp_off", ISSUER),
        ("product_without_mcp", ISSUER),
        ("another_host_of_the_product", "https://synthara.app"),
        ("a_host_of_no_product", "https://evil.example"),
    ],
)
async def test_nothing_of_mcp_exists_where_it_is_not_served(
    build_apex: Callable[..., Apex],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    base_url: str,
) -> None:
    if case == "product_without_mcp":
        without = replace(SYNTHARA_CONFIG, features=SYNTHARA_CONFIG.features - {"mcp"})
        registry = {**PRODUCT_REGISTRY, Product.SYNTHARA: without}
        monkeypatch.setattr("src.core.config.PRODUCT_REGISTRY", registry)
    overrides: dict[str, Any] = {"mcp_enabled": False} if case == "mcp_off" else {}
    apex = build_apex(**overrides)

    async with apex.http(base_url) as http:
        answers = {
            f"{method} {path}": (await http.request(method, path)).status_code
            for method, path in _SURFACE
        }

    assert answers == dict.fromkeys(answers, 404)


@asynccontextmanager
async def _mcp_client_for_token(apex: Apex, token: str) -> AsyncIterator[Client]:
    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=apex.app),
            base_url=ISSUER,
            headers={"Authorization": f"Bearer {token}"},
        ) as transport,
        Client(streamable_http_client(RESOURCE, http_client=transport)) as client,
    ):
        yield client


@asynccontextmanager
async def _connected_client(apex: Apex, user: User) -> AsyncIterator[Client]:
    """Open an SDK MCP client after completing this user's OAuth grant."""
    async with apex.http() as http:
        _, tokens = await _connect(apex, http, user)
    async with _mcp_client_for_token(apex, tokens["access_token"]) as client:
        yield client


def _assert_tool_error_envelope(result: Any, code: str) -> dict[str, Any]:
    assert result.is_error is True
    assert result.structured_content is None
    envelope = json.loads(result.content[0].text)
    assert envelope["error"] == code, envelope
    assert isinstance(envelope["message"], str)
    assert isinstance(envelope["status_code"], int)
    return envelope


async def test_sdk_tool_errors_use_the_standard_envelope(
    build_apex: Callable[..., Apex],
    synthara_user: User,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await db_session.commit()
    apex = build_apex(studio_enabled=True, rate_limit_mcp_tools="100/minute")
    async with apex.http() as http:
        _, tokens = await _connect(apex, http, synthara_user)

    with capture_logs() as error_logs:
        async with _mcp_client_for_token(apex, tokens["access_token"]) as client:
            missing = await client.call_tool("get_artist", {"artist_id": str(uuid4())})
            invalid_cursor = await client.call_tool("list_tracks", {"cursor": "garbage"})
            blank_query = await client.call_tool("list_tracks", {"query": "   "})
    _assert_tool_error_envelope(missing, "not_found")
    _assert_tool_error_envelope(invalid_cursor, "invalid_cursor")
    _assert_tool_error_envelope(blank_query, "bad_request")
    completions = [event for event in error_logs if event["event"] == "mcp.tool.completed"]
    assert len(completions) == 3
    assert any(
        event["tool"] == "get_artist"
        and event["outcome"] == "error"
        and event["error"] == "not_found"
        for event in completions
    )

    async def secret_failure(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("secret-xyz")

    monkeypatch.setattr(StudioCatalogService, "get_artist", secret_failure)
    async with _mcp_client_for_token(apex, tokens["access_token"]) as client:
        internal = await client.call_tool("get_artist", {"artist_id": str(uuid4())})
    assert "secret-xyz" not in _text_content(internal.content[0])
    _assert_tool_error_envelope(internal, "internal_error")

    unavailable_config = replace(SYNTHARA_CONFIG, features=SYNTHARA_CONFIG.features - {"studio"})
    monkeypatch.setattr(
        "src.api.middleware.product.resolve_product_by_domain",
        lambda _hostname: unavailable_config,
    )
    async with _mcp_client_for_token(apex, tokens["access_token"]) as client:
        unavailable = await client.call_tool("list_artists", {})
    _assert_tool_error_envelope(unavailable, "studio_unavailable")


async def test_rate_limit_is_per_grant_and_returns_retry_after(
    build_apex: Callable[..., Apex],
    synthara_user: User,
    db_session: AsyncSession,
) -> None:
    await db_session.commit()
    apex = build_apex(studio_enabled=True, rate_limit_mcp_tools="2/minute")
    async with apex.http() as http:
        _, first_tokens = await _connect(apex, http, synthara_user)

    async with _mcp_client_for_token(apex, first_tokens["access_token"]) as client:
        assert not (await client.call_tool("get_account", {})).is_error
        assert not (await client.call_tool("get_account", {})).is_error
        limited = await client.call_tool("get_account", {})
    envelope = _assert_tool_error_envelope(limited, "too_many_requests")
    assert isinstance(envelope["detail"]["retry_after"], int)

    async with apex.http() as http:
        _, second_tokens = await _connect(apex, http, synthara_user)
    async with _mcp_client_for_token(apex, second_tokens["access_token"]) as client:
        assert not (await client.call_tool("get_account", {})).is_error


async def test_rate_limit_storage_failure_fails_open_through_the_tool(
    build_apex: Callable[..., Apex],
    synthara_user: User,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenLimiter:
        def __init__(self, _storage: object) -> None:
            pass

        async def hit(self, *_args: Any) -> bool:
            raise RedisError("test storage failure")

    monkeypatch.setattr(rate_limit, "MovingWindowRateLimiter", BrokenLimiter)
    await db_session.commit()
    apex = build_apex(studio_enabled=True)
    async with apex.http() as http:
        _, tokens = await _connect(apex, http, synthara_user)

    with capture_logs() as logs:
        async with _mcp_client_for_token(apex, tokens["access_token"]) as client:
            result = await client.call_tool("get_account", {})

    assert result.is_error is False
    assert any(event["event"] == "rate_limit.storage_error" for event in logs)
