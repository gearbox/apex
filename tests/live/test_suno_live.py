"""Opt-in, local-only contract test of the Suno adapter against Suno itself (SL-11.7).

    SUNO_LIVE_TOKENS_FILE=/path/suno_tokens.json uv run pytest -m live_suno tests/live/test_suno_live.py -s --no-cov

``SUNO_LIVE_TOKENS_FILE`` is what the spike's ``run --keep-tokens`` wrote. The client it was
issued to is read from ``SUNO_LIVE_CLIENT_FILE``, by default ``suno_spike_client.json`` next to the
tokens file. **Never in CI**: Suno rotates the refresh token on every refresh and the new one is
written back to the tokens file, which a CI secret cannot do.

It refreshes the token, calls every port method against the account's own library and requires each
answer to decode. It **never sends ``confirm``**, so it cannot spend a download credit, and it
never fetches the download URL. The first time the download answers ``processing`` or
``requires_credit`` (shapes never observed so far), the answer's **redacted** shape is saved under
``tests/fixtures/suno/`` for review. It prints counts only: no titles, ids, lyrics or URLs.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

from src.integrations.suno.errors import SunoError
from src.integrations.suno.http_client import HttpSunoClient
from src.integrations.suno.oauth import SunoOAuthClient
from src.integrations.suno.transport import build_suno_http_client
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import Sequence

    import httpx

    from src.core.external_providers import TokenSet


class _LiveInputs(NamedTuple):
    tokens_path: Path
    identity: dict[str, str]
    refresh_token: str
    scope: str | None


_TOKENS_ENV = "SUNO_LIVE_TOKENS_FILE"
_CLIENT_ENV = "SUNO_LIVE_CLIENT_FILE"
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "suno"
# The only string values a saved shape keeps: Suno's machine fields.
_SAFE_KEYS = frozenset({"status", "code", "reason", "format", "type"})
_MAX_PAGES = 200

pytestmark = [
    pytest.mark.live_suno,
    pytest.mark.skipif(not os.environ.get(_TOKENS_ENV), reason=f"{_TOKENS_ENV} is not set"),
]


def _shape(value: Any, key: str | None = None) -> Any:
    """The spike's redaction: strings become ``<str:N>`` unless they are machine fields."""
    if isinstance(value, dict):
        return {k: _shape(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return {"<list>": len(value), "first": _shape(value[0], key)} if value else []
    if isinstance(value, str):
        return value if key in _SAFE_KEYS else f"<str:{len(value)}>"
    return value


def _write_tokens(path: Path, tokens: TokenSet) -> None:
    """Owner-only, and atomic: a half-written file would lose the rotated refresh token."""
    previous_scope = json.loads(path.read_text()).get("scope")
    temporary = path.with_name(f".{path.name}.new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(
            {
                "access_token": tokens.access,
                "refresh_token": tokens.refresh,
                "scope": previous_scope if tokens.scope is None else tokens.scope,
            },
            handle,
        )
    temporary.replace(path)


def _inputs() -> _LiveInputs:
    """The tokens file, registered client, refresh token and scope recorded in that file."""
    tokens_path = Path(os.environ[_TOKENS_ENV]).expanduser()
    tokens = json.loads(tokens_path.read_text())
    scope = tokens.get("scope")
    assert scope is None or isinstance(scope, str), "Live token file scope must be a string."
    client_path = Path(
        os.environ.get(_CLIENT_ENV) or tokens_path.with_name("suno_spike_client.json")
    ).expanduser()
    identity = json.loads(client_path.read_text())
    return _LiveInputs(tokens_path, identity, tokens["refresh_token"], scope)


def scope_problem(
    granted: str | None,
    *,
    allowed: Sequence[frozenset[str]],
    requestable: frozenset[str],
) -> str | None:
    """Why a live grant does not stand for one of the product's own requests, or ``None``."""
    if not granted:
        return "the tokens file records no scope; obtain a new grant"
    requested = frozenset(granted.split()) & requestable
    if requested in allowed:
        return None
    return (
        f"grant covers {sorted(requested)}, the product requests one of "
        f"{[sorted(scopes) for scopes in allowed]}; obtain a grant with the product's scopes"
    )


async def _requestable(http: httpx.AsyncClient, settings: Any) -> frozenset[str]:
    """Fetch requestable OAuth scopes from Suno's discovery document, without logging its body."""
    response = await http.get(settings.suno_auth_server_metadata_url)
    response.raise_for_status()
    try:
        document = response.json()
    except ValueError as exc:
        raise AssertionError("Suno OAuth discovery document is not valid JSON.") from exc
    scopes = document.get("scopes_supported") if isinstance(document, dict) else None
    if not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes):
        raise AssertionError(
            "Suno OAuth discovery document must contain a scopes_supported list of strings."
        )
    return frozenset(scopes)


async def _assert_live_scope(
    http: httpx.AsyncClient,
    settings: Any,
    tokens: TokenSet,
    original_scope: str | None,
    *,
    generation: bool,
) -> None:
    granted = tokens.scope or original_scope
    requestable = await _requestable(http, settings)
    import_request = frozenset(settings.suno_scopes.split())
    generate_request = import_request | frozenset(settings.suno_generate_scopes.split())
    allowed = (generate_request,) if generation else (import_request, generate_request)
    problem = scope_problem(granted, allowed=allowed, requestable=requestable)
    assert problem is None, problem


async def test_every_port_method_decodes_sunos_own_answers() -> None:
    inputs = _inputs()
    settings = hermetic_settings()
    last_body: list[Any] = []

    async def keep_shape(response: httpx.Response) -> None:
        await response.aread()
        try:
            last_body[:] = [_shape(response.json())]
        except ValueError:
            last_body[:] = ["<not json>"]

    async with build_suno_http_client(timeout_s=60) as http:
        oauth = SunoOAuthClient(
            http,
            client_id=inputs.identity["client_id"],
            client_secret=inputs.identity["client_secret"],
            redirect_uri=inputs.identity["redirect_uri"],
            metadata_url=settings.suno_auth_server_metadata_url,
            resource=settings.suno_resource,
            scopes=settings.suno_scopes,
        )
        tokens = await oauth.refresh(inputs.refresh_token)
        _write_tokens(inputs.tokens_path, tokens)  # first: the old refresh token is spent now
        await _assert_live_scope(http, settings, tokens, inputs.scope, generation=False)
        http.event_hooks["response"].append(keep_shape)
        client = HttpSunoClient(http, base_url=settings.suno_api_base_url)
        token = tokens.access

        try:
            # The whole library, so the last page's shape is decoded too.
            songs = []
            cursor: str | None = None
            for _ in range(_MAX_PAGES):
                page = await client.list_songs(token, cursor=cursor, limit=50)
                songs.extend(page.items)
                cursor = page.next_cursor
                if cursor is None:
                    break
            complete = [song for song in songs if song.status == "complete"]
            assert complete, "the account has no complete song to read"
            with_lyrics = [song for song in complete if (song.lyrics or "").strip()]
            chosen = (with_lyrics or complete)[0]

            song = await client.get_song(token, chosen.id)
            assert (song.id, song.status) == (chosen.id, "complete")
            alignment = await client.get_lyrics_alignment(token, chosen.id)
            # Never ``confirm``: a download that costs a credit answers ``requires_credit``.
            download = await client.request_download(token, chosen.id, fmt="mp3", confirm=False)
        except SunoError as error:
            pytest.fail(f"Suno {error.code}; the last answer's redacted shape: {last_body}")

        if download.status != "ok":
            saved = _FIXTURES / f"download_{download.status}.redacted.json"
            if not saved.exists():
                saved.write_text(json.dumps(last_body[0], indent=2) + "\n")
                print(f"first sight of this answer: review {saved}")  # noqa: T201

    print(  # noqa: T201 - counts only
        f"songs={len(songs)} complete={len(complete)} with_lyrics={len(with_lyrics)} "
        f"with_negative_style={sum(bool(s.negative_style) for s in songs)} "
        f"alignment={alignment.status} words={len(alignment.words)} "
        f"download={download.status}"
    )


async def test_analysis_shape_for_a_complete_song() -> None:
    inputs = _inputs()
    settings = hermetic_settings()
    last_body: list[Any] = []

    async def keep_analysis_shape(response: httpx.Response) -> None:
        if response.request.url.path.endswith("/analysis"):
            await response.aread()
            try:
                last_body[:] = [_shape(response.json())]
            except ValueError:
                last_body[:] = ["<not json>"]

    async with build_suno_http_client(timeout_s=60) as http:
        oauth = SunoOAuthClient(
            http,
            client_id=inputs.identity["client_id"],
            client_secret=inputs.identity["client_secret"],
            redirect_uri=inputs.identity["redirect_uri"],
            metadata_url=settings.suno_auth_server_metadata_url,
            resource=settings.suno_resource,
            scopes=settings.suno_scopes,
        )
        tokens = await oauth.refresh(inputs.refresh_token)
        _write_tokens(inputs.tokens_path, tokens)
        await _assert_live_scope(http, settings, tokens, inputs.scope, generation=False)
        http.event_hooks["response"].append(keep_analysis_shape)
        client = HttpSunoClient(http, base_url=settings.suno_api_base_url)
        page = await client.list_songs(tokens.access, cursor=None, limit=50)
        chosen = next((song for song in page.items if song.status == "complete"), None)
        assert chosen is not None, "the account has no complete song on the first page"
        try:
            analysis = await client.get_analysis(tokens.access, chosen.id)
        finally:
            if last_body:
                (_FIXTURES / "analysis_live.redacted.json").write_text(
                    json.dumps(last_body[0], indent=2) + "\n"
                )
        assert analysis.status in {"processing", "complete", "unavailable"}
        print(  # noqa: T201
            f"analysis={analysis.status} beats={len(analysis.beats)} sections={len(analysis.sections)}"
        )
