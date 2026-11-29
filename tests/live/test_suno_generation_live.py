"""Opt-in, **paid**, local-only proof of the generation half of the Suno adapter (S2b, §11.10).

    SUNO_LIVE_PAID=1 SUNO_LIVE_TOKENS_FILE=/path/suno_tokens.json \\
        uv run pytest -m live_suno tests/live/test_suno_generation_live.py -s --no-cov

**It spends the account's own Suno credits**: one generation (about 10 credits for its two songs),
and **no** download credit: it never sends ``confirm``. Skipped unless **both**
``SUNO_LIVE_TOKENS_FILE`` and ``SUNO_LIVE_PAID=1`` are set; never in CI. The tokens file is as for
``test_suno_live.py`` (the refresh token rotates and is written back), and its grant must include
``credits:spend``. A re-run within Suno's idempotency window replays the same songs and costs
nothing.

What it proves, which the code had to infer from Suno's tool definitions: ``POST /audio`` with the
``Idempotency-Key`` header and the ``Idempotency-Replayed`` answer, the clip states while a song is
made, ``GET /voices``, ``GET /audio/{id}/stream`` (with and without ``Range``, and **whether it
redirects**) and the download's ``requires_credit`` answer.

Every answer's **redacted** shape is saved under ``tests/fixtures/suno/live_*.redacted.json`` for
review (strings become ``<str:N>`` except machine fields; a redirect keeps its host only, which is
what ``SUNO_STREAM_HOST_SUFFIXES`` needs). Only counts and statuses are printed.

The adapter's request has no ``duration`` field (the port is fixed to the fields S2b sends), so
this test adds ``duration: 30`` to the encoded body itself, to keep the songs short.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

import pytest

from src.integrations.suno import http_client as http_client_module
from src.integrations.suno.errors import SunoError
from src.integrations.suno.http_client import HttpSunoClient
from src.integrations.suno.oauth import SunoOAuthClient
from src.integrations.suno.port import SunoCreateBody
from src.integrations.suno.transport import build_suno_http_client
from tests.live.test_suno_live import _inputs, _write_tokens
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "suno"
_IDEMPOTENCY_KEY: Final = "apex-live-suno-generation-v1"
_BODY: Final = SunoCreateBody(
    instrumental=True,
    title="Apex live test",
    style="calm ambient, soft pads",
)
_DURATION_S: Final = 30
_STREAM_SAMPLE_BYTES: Final = 64 * 1024
_POLL_SECONDS: Final = 5
_POLL_LIMIT_S: Final = 600
# The only string values a saved shape keeps: Suno's machine fields.
_SAFE_KEYS: Final = frozenset(
    {"status", "code", "reason", "format", "type", "model", "features", "allowed_models", "source"}
)
_KEPT_HEADERS: Final = (
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "content-encoding",
    "idempotency-replayed",
    "retry-after",
)

pytestmark = [
    pytest.mark.live_suno,
    pytest.mark.skipif(
        not (os.environ.get("SUNO_LIVE_TOKENS_FILE") and os.environ.get("SUNO_LIVE_PAID") == "1"),
        reason="paid live test: set SUNO_LIVE_TOKENS_FILE and SUNO_LIVE_PAID=1",
    ),
]


def _shape(value: Any, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {k: _shape(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return {"<list>": len(value), "first": _shape(value[0], key)} if value else []
    if isinstance(value, str):
        return value if key in _SAFE_KEYS else f"<str:{len(value)}>"
    return value


def _headers(headers: Mapping[str, str]) -> dict[str, str]:
    kept = {name: headers[name] for name in _KEPT_HEADERS if name in headers}
    if location := headers.get("location"):
        kept["location_host"] = urlsplit(location).hostname or "<relative>"
    return kept


def _save(name: str, content: object) -> None:
    path = _FIXTURES / f"live_{name}.redacted.json"
    path.write_text(json.dumps(content, indent=2, sort_keys=True) + "\n")


async def _probe_stream(
    http: httpx.AsyncClient, base: str, token: str, song_id: str, range_header: str | None
) -> dict[str, Any]:
    """The stream's own answer, read without following anything: status, headers, whether it
    redirected, and how many bytes (at most 64 KB) arrived."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "audio/*",
        "Accept-Encoding": "identity",
    }
    if range_header is not None:
        headers["Range"] = range_header
    request = http.build_request("GET", f"{base}/audio/{song_id}/stream", headers=headers)
    response = await http.send(request, stream=True)
    try:
        received = 0
        if response.status_code in (200, 206):
            async for chunk in response.aiter_raw():
                received += len(chunk)
                if received >= _STREAM_SAMPLE_BYTES:
                    break
    finally:
        await response.aclose()
    return {
        "status_code": response.status_code,
        "redirected": 300 <= response.status_code < 400,
        "headers": _headers(response.headers),
        "bytes_read": received,
        "sent_range": range_header,
    }


async def test_generation_on_a_real_account(monkeypatch: pytest.MonkeyPatch) -> None:
    tokens_path, identity, refresh_token = _inputs()
    settings = hermetic_settings()
    base = settings.suno_api_base_url
    answers: list[tuple[str, int, dict[str, str], Any]] = []
    real_encode = http_client_module._creation_json
    monkeypatch.setattr(
        http_client_module,
        "_creation_json",
        lambda body: {**real_encode(body), "duration": _DURATION_S},
    )

    async def record(response: httpx.Response) -> None:
        if "/stream" in response.request.url.path:
            return  # a body we must not read whole
        await response.aread()
        try:
            body = _shape(response.json())
        except ValueError:
            body = "<not json>"
        answers.append(
            (response.request.url.path, response.status_code, _headers(response.headers), body)
        )

    def last(path_suffix: str) -> tuple[int, dict[str, str], Any]:
        for path, status, headers, body in reversed(answers):
            if path.endswith(path_suffix):
                return status, headers, body
        raise AssertionError(f"no answer for {path_suffix}")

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
        if tokens.scope is not None:
            assert "credits:spend" in tokens.scope.split(), "the grant does not allow spending"
        http.event_hooks["response"].append(record)
        client = HttpSunoClient(http, base_url=base)
        token = tokens.access

        try:
            # 1. the account
            account = await client.get_account(token)
            _save(
                "account_usage",
                dict(zip(("status", "headers", "body"), last("/account/usage"), strict=True)),
            )
            assert account.allowed_models

            # 2 and 3. one generation, then the same key again: the same songs, replayed
            first = await client.create_song(token, _BODY, idempotency_key=_IDEMPOTENCY_KEY)
            _save("creation", dict(zip(("status", "headers", "body"), last("/audio"), strict=True)))
            again = await client.create_song(token, _BODY, idempotency_key=_IDEMPOTENCY_KEY)
            _save(
                "creation_replay",
                dict(zip(("status", "headers", "body"), last("/audio"), strict=True)),
            )
            assert again.clip_ids == first.clip_ids
            assert again.replayed

            # 4. poll until both settle, keeping one shape per state seen
            seen: dict[str, Any] = {}
            streamable: str | None = None
            waited = 0
            statuses: dict[str, str] = {}
            while waited <= _POLL_LIMIT_S:
                for clip_id in first.clip_ids:
                    song = await client.get_song(token, clip_id)
                    statuses[clip_id] = song.status
                    seen.setdefault(song.status, last(f"/audio/{clip_id}")[2])
                    if streamable is None and song.status in ("streaming", "complete"):
                        streamable = clip_id
                        # 6. while it is being made: the stream, whole and ranged
                        probes = [
                            await _probe_stream(http, base, token, clip_id, None),
                            await _probe_stream(
                                http, base, token, clip_id, f"bytes=0-{_STREAM_SAMPLE_BYTES - 1}"
                            ),
                        ]
                        _save("stream", probes)
                        print(  # noqa: T201 - statuses and redirect hosts only
                            "stream: "
                            + ", ".join(
                                f"{p['status_code']} redirected={p['redirected']} "
                                f"{p['headers'].get('location_host', '')}"
                                for p in probes
                            )
                        )
                if all(status in ("complete", "error") for status in statuses.values()):
                    break
                await asyncio.sleep(_POLL_SECONDS)
                waited += _POLL_SECONDS
            for status, shape in seen.items():
                _save(f"clip_{status}", shape)
            assert streamable is not None, "no clip became playable"

            # 5. voices
            voices = await client.list_voices(
                token, collection="own", cursor=None, limit=20, query=None
            )
            _save("voices", dict(zip(("status", "headers", "body"), last("/voices"), strict=True)))

            # 7. a download without confirm: never spends a credit
            complete = next((c for c, s in statuses.items() if s == "complete"), None)
            download_status = "skipped"
            if complete is not None:
                download = await client.request_download(token, complete, fmt="mp3", confirm=False)
                for _ in range(30):
                    if download.status != "processing":
                        break
                    await asyncio.sleep(2)
                    download = await client.request_download(
                        token, complete, fmt="mp3", confirm=False
                    )
                download_status = download.status
                _save(
                    f"download_{download.status}",
                    dict(zip(("status", "headers", "body"), last("/download"), strict=True)),
                )
        except SunoError as error:
            path, status, _, body = answers[-1] if answers else ("<none>", 0, {}, None)
            _save(
                "refusal", {"path_suffix": path.rsplit("/", 1)[-1], "status": status, "body": body}
            )
            pytest.fail(f"Suno {error.code} (HTTP {status}); the redacted answer is saved")

    print(  # noqa: T201 - counts and statuses only
        f"clips={len(first.clip_ids)} replayed={again.replayed} "
        f"statuses={sorted(set(statuses.values()))} voices={len(voices.items)} "
        f"download={download_status}; review tests/fixtures/suno/live_*.redacted.json"
    )
