"""Local, free diagnosis of Suno's ``GET /v0/audio/{id}/stream`` 403 (not for the repo).

Run from the apex checkout, with the same tokens/client files as the live tests:

    cp ~/Downloads/suno_stream_probe.py scripts/
    PYTHONPATH=. SUNO_LIVE_TOKENS_FILE=/path/suno_tokens.json \
        uv run python scripts/suno_stream_probe.py [clip_id ...]

It spends nothing: one token refresh (the rotated refresh token is written back first, exactly as
the live tests do), then read-only calls. For every clip it prints what apex's logs deliberately
leave out: Suno's full error body (including ``message``), ``WWW-Authenticate`` and the redirect
host. Output stays on your console. Paste it back into the chat; it carries no tokens.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from src.core.config import Settings
from src.integrations.suno.oauth import SunoOAuthClient
from src.integrations.suno.transport import build_suno_http_client

# Defaults: one song apex made over REST, one made over MCP, one made on suno.com.
DEFAULT_CLIPS = (
    "fb26dc06-4c99-46b9-9cc0-306ab1c7ff4f",  # "Red Road", 8 Dec 19:32Z (Synthara, REST)
    "276d8bdb-70f2-49ad-b6fa-b20dad6df049",  # "Apex live test", 8 Dec 21:22Z (MCP probe)
    "fc9dcbbf-cdab-4ffc-9d68-dadc405c274c",  # "Cat on a road", 8 Dec 19:37Z (suno.com)
)
SHOWN_HEADERS = (
    "content-type",
    "content-length",
    "accept-ranges",
    "content-range",
    "www-authenticate",
    "cache-control",
    "x-request-id",
)


def _token_files() -> tuple[Path, dict[str, str], dict[str, str]]:
    """The tokens file, the registered client and the token file's contents (as the live tests)."""
    tokens_path = Path(os.environ["SUNO_LIVE_TOKENS_FILE"]).expanduser()
    client_path = Path(
        os.environ.get("SUNO_LIVE_CLIENT_FILE") or tokens_path.with_name("suno_spike_client.json")
    ).expanduser()
    if tokens_path.resolve() == client_path.resolve():
        sys.exit(
            "SUNO_LIVE_TOKENS_FILE points at the client file. Point it at the tokens file the spike's "
            "`run --keep-tokens` wrote (it holds refresh_token); the client file is found next to it."
        )
    stored = json.loads(tokens_path.read_text())
    if not isinstance(stored.get("refresh_token"), str):
        sys.exit(f"{tokens_path.name} has no refresh_token: it is not a tokens file.")
    return tokens_path, json.loads(client_path.read_text()), stored


def _write_tokens(path: Path, access: str, refresh: str, scope: str | None) -> None:
    """Owner-only and atomic, like the live tests: the old refresh token is already spent."""
    temporary = path.with_name(f".{path.name}.new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump({"access_token": access, "refresh_token": refresh, "scope": scope}, handle)
    temporary.replace(path)


def _default(field: str) -> str:
    """A Suno setting's code default, read without building (and validating) Settings."""
    value = Settings.model_fields[field].default
    assert isinstance(value, str)
    return value


def _headers(response: httpx.Response) -> dict[str, str]:
    shown = {name: response.headers[name] for name in SHOWN_HEADERS if name in response.headers}
    if "location" in response.headers:
        shown["location_host"] = urlsplit(response.headers["location"]).hostname or "?"
    return shown


async def _body(response: httpx.Response) -> object:
    if response.status_code < 400:
        return None
    raw = (await response.aread())[:4096]
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")


async def _probe_stream(
    http: httpx.AsyncClient, url: str, token: str, *, label: str, extra: dict[str, str]
) -> None:
    headers = {"Authorization": f"Bearer {token}", **extra}
    async with http.stream("GET", url, headers=headers) as response:
        print(f"    stream[{label}]: {response.status_code} {_headers(response)}")
        body = await _body(response)
        if body is not None:
            print(f"      error body: {body}")


async def main(clips: list[str]) -> None:
    tokens_path, identity, stored = _token_files()
    async with build_suno_http_client(timeout_s=30) as http:
        oauth = SunoOAuthClient(
            http,
            client_id=identity["client_id"],
            client_secret=identity["client_secret"],
            redirect_uri=identity["redirect_uri"],
            metadata_url=_default("suno_auth_server_metadata_url"),
            resource=_default("suno_resource"),
            scopes=_default("suno_scopes"),
        )
        tokens = await oauth.refresh(stored["refresh_token"])
        scope = tokens.scope or stored.get("scope")
        _write_tokens(tokens_path, tokens.access, tokens.refresh, scope)  # first: old one is spent
        print(f"granted scope: {scope!r}")
        base = _default("suno_api_base_url").rstrip("/")
        auth = {"Authorization": f"Bearer {tokens.access}"}

        for clip in clips:
            print(f"\nclip {clip}")
            song = await http.get(f"{base}/audio/{clip}", headers=auth)
            if song.status_code == 200:
                payload = song.json()
                print(f"    audio: 200 status={payload.get('status')!r} keys={sorted(payload)}")
            else:
                print(f"    audio: {song.status_code} {_headers(song)} body={await _body(song)}")
            url = f"{base}/audio/{clip}/stream"
            await _probe_stream(
                http, url, tokens.access, label="range", extra={"Range": "bytes=0-1"}
            )
            await _probe_stream(http, url, tokens.access, label="plain", extra={})
            await _probe_stream(
                http, url, tokens.access, label="accept-audio", extra={"Accept": "audio/*"}
            )


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:] or list(DEFAULT_CLIPS)))
