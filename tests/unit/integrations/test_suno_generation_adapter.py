"""The generation half of the Suno REST adapter (S2b, prompt §5 and §11.1): creation, the account,
voices, the download's remaining credits and the audio stream.

The fixtures are the shapes recorded on 2026-11-29 with every text and id invented
(``src/integrations/suno/wire.py`` says where each comes from).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from src.integrations.suno.errors import (
    SunoAccessNotEnabled,
    SunoDownloadRequiresCredit,
    SunoError,
    SunoUnavailable,
)
from src.integrations.suno.http_client import HttpSunoClient
from src.integrations.suno.port import SunoCreateBody
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    from collections.abc import Callable

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "suno"
_BASE = "https://api.suno.com/v0"
_TOKEN = "secret-access-token-8e1d4b"
_SONG = "a1b2c3d4-0000-4000-8000-000000000001"
_KEY = "apex-sg-0190d6e4-0000-7000-8000-000000000000"
_PRIVATE = ("Quiet Harbour", "I count the boats", "Evening Alto", _TOKEN, _SONG)


def fixture(name: str) -> Any:
    return json.loads((_FIXTURES / f"{name}.json").read_text())


class _Suno:
    """A scripted Suno: every request is recorded and answered by ``handler``."""

    def __init__(
        self,
        handler: Callable[[httpx.Request], httpx.Response],
    ) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler
        self.http = build_suno_http_client(
            timeout_s=5, base_url=_BASE, transport=httpx.MockTransport(self._answer)
        )
        self.client = HttpSunoClient(self.http, base_url=_BASE)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)


def _json(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> _Suno:
    return _Suno(lambda _request: httpx.Response(status, json=body, headers=headers))


_CUSTOM = SunoCreateBody(
    instrumental=False,
    title="Quiet Harbour",
    style="slow folk, brushed drums, 80 BPM",
    negative_style="autotune",
    lyrics="[Verse]\nI count the boats",
    model="v6",
    vocal_gender="female",
)


def test_the_request_body_and_its_repr_hold_no_text_in_the_repr() -> None:
    text = repr(_CUSTOM)

    for private in ("Quiet Harbour", "I count the boats", "slow folk", "autotune"):
        assert private not in text, private


async def test_a_streaming_clip_decodes_with_its_page_and_no_duration() -> None:
    song = await _json(fixture("audio_streaming")).client.get_song(_TOKEN, _SONG)

    assert (song.status, song.duration_s) == ("streaming", None)
    assert song.song_url == f"https://suno.example/song/{_SONG}"
    assert song.image_url == "https://cdn.suno.example/covers/a1b2c3d4.jpeg"
    assert "suno.example/song" not in repr(song)


async def test_a_song_page_that_is_not_https_is_not_passed_on() -> None:
    body = {**fixture("audio_streaming"), "song_url": "javascript:alert(1)"}

    song = await _json(body).client.get_song(_TOKEN, _SONG)

    assert song.song_url is None


# ---------------------------------------------------------------------------
# the account and the voices
# ---------------------------------------------------------------------------


async def test_the_account_decodes_the_recorded_usage() -> None:
    suno = _json(fixture("account_usage"))

    account = await suno.client.get_account(_TOKEN)

    assert (account.plan_name, account.credits_remaining) == ("Pro Plan", 2480)
    assert (account.download_credits_remaining, account.monthly_limit) == (16, 2500)
    assert account.allowed_models == ("v6-mini", "v6", "v6-wild")
    assert {"generate.custom", "controls.advanced", "voices", "audio.download"} <= account.features
    assert str(suno.requests[0].url) == f"{_BASE}/account/usage"


@pytest.mark.parametrize(
    "path",
    [
        ("allowed_models",),
        ("features",),
        ("suno_account",),
        ("suno_account", "plan"),
        ("suno_account", "plan", "name"),
        ("suno_account", "credits_remaining"),
        ("suno_account", "download_credits_remaining"),
        ("suno_account", "monthly_limit"),
    ],
    ids=".".join,
)
async def test_an_account_missing_a_field_we_read_is_unavailable(path: tuple[str, ...]) -> None:
    body = fixture("account_usage")
    target = body
    for key in path[:-1]:
        target = target[key]
    del target[path[-1]]

    with pytest.raises(SunoUnavailable):
        await _json(body).client.get_account(_TOKEN)


async def test_voices_decode_the_recorded_page_without_a_next_cursor() -> None:
    suno = _json(fixture("voices"))

    page = await suno.client.list_voices(
        _TOKEN, collection="own", cursor=None, limit=20, query=None
    )

    first, second = page.items
    assert (first.name, first.is_owned) == ("Evening Alto", True)
    assert first.image_url == "https://cdn.suno.example/voices/b2c3d4e5.jpeg"
    assert second.image_url is None
    assert page.next_cursor is None
    assert str(suno.requests[0].url) == f"{_BASE}/voices?collection=own&limit=20"
    assert "Evening Alto" not in repr(page)


async def test_voices_send_the_cursor_and_the_query() -> None:
    suno = _json({"voices": [], "next_cursor": "next"})

    page = await suno.client.list_voices(
        _TOKEN, collection="loved", cursor="c+/=", limit=5, query="alto"
    )

    assert page.next_cursor == "next"
    assert dict(suno.requests[0].url.params) == {
        "collection": "loved",
        "limit": "5",
        "cursor": "c+/=",
        "query": "alto",
    }


@pytest.mark.parametrize(
    "body",
    [
        {"items": []},
        {"voices": [{"id": "v", "name": "n"}]},
        {"voices": [{"name": "n", "is_owned": True}]},
        {"voices": [{"id": "v", "is_owned": True}]},
    ],
    ids=["items-key", "no-owned", "no-id", "no-name"],
)
async def test_a_voice_page_of_another_shape_is_unavailable(body: dict[str, object]) -> None:
    with pytest.raises(SunoUnavailable):
        await _json(body).client.list_voices(
            _TOKEN, collection="own", cursor=None, limit=5, query=None
        )


@pytest.mark.parametrize(
    ("status", "expected"), [(403, SunoAccessNotEnabled), (404, SunoUnavailable)]
)
async def test_account_reads_map_a_refusal_like_the_library(
    status: int, expected: type[SunoError]
) -> None:
    for call in (
        lambda client: client.get_account(_TOKEN),
        lambda client: client.list_voices(
            _TOKEN, collection="own", cursor=None, limit=5, query=None
        ),
    ):
        with pytest.raises(SunoError) as caught:
            await call(_json({"code": "not_found"}, status=status).client)
        assert type(caught.value) is expected


async def test_a_download_that_needs_a_credit_says_how_many_are_left() -> None:
    download = await _json(fixture("download_requires_credit")).client.request_download(
        _TOKEN, _SONG, fmt="mp3", confirm=False
    )

    assert (download.status, download.credits_remaining) == ("requires_credit", 16)
    assert download.url is None
    assert SunoDownloadRequiresCredit(download.credits_remaining).detail == {
        "confirm_field": "confirm_download_credit",
        "download_credits_remaining": 16,
    }


async def test_a_download_of_a_generated_song_decodes() -> None:
    download = await _json(fixture("download_ok_generated")).client.request_download(
        _TOKEN, _SONG, fmt="mp3", confirm=True
    )

    assert download.status == "ok"
    assert download.credits_remaining is None
    assert "fixture-signature" not in repr(download)
