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
from typing import TYPE_CHECKING, Any

import pytest

from src.core.config import Settings
from src.integrations.suno.errors import SunoError
from src.integrations.suno.http_client import HttpSunoClient
from src.integrations.suno.oauth import SunoOAuthClient
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    import httpx

    from src.core.external_providers import TokenSet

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


def _inputs() -> tuple[Path, dict[str, str], str]:
    """The tokens file, the registered client and the current refresh token."""
    tokens_path = Path(os.environ[_TOKENS_ENV]).expanduser()
    tokens = json.loads(tokens_path.read_text())
    scope = tokens.get("scope")
    assert isinstance(scope, str) and set(scope.split()) == set(Settings().suno_scopes.split()), (
        "Live token file scope must exactly match the configured SUNO_SCOPES; obtain a new grant."
    )
    client_path = Path(
        os.environ.get(_CLIENT_ENV) or tokens_path.with_name("suno_spike_client.json")
    ).expanduser()
    identity = json.loads(client_path.read_text())
    return tokens_path, identity, tokens["refresh_token"]


async def test_every_port_method_decodes_sunos_own_answers() -> None:
    tokens_path, identity, refresh_token = _inputs()
    settings = Settings()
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
            client_id=identity["client_id"],
            client_secret=identity["client_secret"],
            redirect_uri=identity["redirect_uri"],
            metadata_url=settings.suno_auth_server_metadata_url,
            resource=settings.suno_resource,
            scopes=settings.suno_scopes,
        )
        tokens = await oauth.refresh(refresh_token)
        _write_tokens(tokens_path, tokens)  # first: the old refresh token is spent now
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
    tokens_path, identity, refresh_token = _inputs()
    settings = Settings()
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
            client_id=identity["client_id"],
            client_secret=identity["client_secret"],
            redirect_uri=identity["redirect_uri"],
            metadata_url=settings.suno_auth_server_metadata_url,
            resource=settings.suno_resource,
            scopes=settings.suno_scopes,
        )
        tokens = await oauth.refresh(refresh_token)
        _write_tokens(tokens_path, tokens)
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
