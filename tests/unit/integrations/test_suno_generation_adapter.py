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
from structlog.testing import capture_logs

from src.core.external_providers import ProviderUnauthorizedError
from src.integrations.suno.errors import (
    SunoAccessNotEnabled,
    SunoDownloadRequiresCredit,
    SunoError,
    SunoFeatureNotOnPlan,
    SunoIdempotencyConflict,
    SunoInsufficientCredits,
    SunoRateLimited,
    SunoRequestRefused,
    SunoSongNotFound,
    SunoUnauthorized,
    SunoUnavailable,
    SunoVoiceNotFound,
)
from src.integrations.suno.http_client import HttpSunoClient
from src.integrations.suno.port import SunoCreateBody, SunoCreateControls
from src.integrations.suno.stream import SunoStreamFetcher
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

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
        *,
        redirect_handler: Callable[[httpx.Request], httpx.Response] | None = None,
        redirect_suffixes: tuple[str, ...] = (),
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.media_requests: list[httpx.Request] = []
        self._handler = handler
        self._redirect_handler = redirect_handler
        self.http = build_suno_http_client(
            timeout_s=5, base_url=_BASE, transport=httpx.MockTransport(self._answer)
        )
        redirects = None
        if redirect_handler is not None:
            redirects = SunoStreamFetcher(
                build_suno_http_client(timeout_s=5, transport=httpx.MockTransport(self._media)),
                host_suffixes=redirect_suffixes,
            )
        self.client = HttpSunoClient(self.http, base_url=_BASE, stream_redirects=redirects)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    def _media(self, request: httpx.Request) -> httpx.Response:
        self.media_requests.append(request)
        assert self._redirect_handler is not None
        return self._redirect_handler(request)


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


# ---------------------------------------------------------------------------
# creation
# ---------------------------------------------------------------------------


async def test_a_creation_posts_the_body_with_its_idempotency_key() -> None:
    suno = _json(fixture("creation"))

    creation = await suno.client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)

    assert creation.id == _SONG
    assert creation.clip_ids == (_SONG, "a1b2c3d4-0000-4000-8000-000000000002")
    assert (creation.status, creation.replayed) == ("submitted", False)
    (request,) = suno.requests
    assert (request.method, str(request.url)) == ("POST", f"{_BASE}/audio")
    assert request.headers["idempotency-key"] == _KEY
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"
    assert json.loads(request.content) == {
        "title": "Quiet Harbour",
        "style": "slow folk, brushed drums, 80 BPM",
        "negative_style": "autotune",
        "lyrics": "[Verse]\nI count the boats",
        "instrumental": False,
        "model": "v6",
        "vocal_gender": "female",
    }


async def test_every_unset_field_is_left_out_of_the_body() -> None:
    suno = _json(fixture("creation"))

    await suno.client.create_song(_TOKEN, SunoCreateBody(instrumental=True), idempotency_key=_KEY)

    assert json.loads(suno.requests[0].content) == {"instrumental": True}


async def test_controls_are_sent_in_a_fixed_order_and_empty_controls_are_omitted() -> None:
    suno = _json(fixture("creation"))

    await suno.client.create_song(
        _TOKEN,
        SunoCreateBody(
            instrumental=False,
            controls=SunoCreateControls(style_influence=0.89, weirdness=0.63, variety=2),
        ),
        idempotency_key=_KEY,
    )
    await suno.client.create_song(
        _TOKEN,
        SunoCreateBody(instrumental=False, controls=SunoCreateControls()),
        idempotency_key=f"{_KEY}-empty",
    )

    assert json.loads(suno.requests[0].content) == {
        "instrumental": False,
        "controls": {"style_influence": 0.89, "weirdness": 0.63, "variety": 2},
    }
    assert list(json.loads(suno.requests[0].content)["controls"]) == [
        "style_influence",
        "weirdness",
        "variety",
    ]
    assert json.loads(suno.requests[1].content) == {"instrumental": False}


async def test_a_retry_with_the_same_body_sends_byte_identical_input() -> None:
    suno = _json(fixture("creation"))

    for _ in range(2):
        await suno.client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)

    first, second = suno.requests
    assert first.content == second.content
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"]


@pytest.mark.parametrize(
    ("header", "replayed"),
    [("true", True), ("True", True), ("false", False), (None, False)],
)
async def test_a_replay_is_read_from_its_header(header: str | None, replayed: bool) -> None:
    headers = {} if header is None else {"Idempotency-Replayed": header}

    creation = await _json(fixture("creation"), headers=headers).client.create_song(
        _TOKEN, _CUSTOM, idempotency_key=_KEY
    )

    assert creation.replayed is replayed


async def test_an_answer_without_clip_ids_is_the_one_clip() -> None:
    body = fixture("creation")
    del body["clip_ids"]

    creation = await _json(body).client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)

    assert creation.clip_ids == (_SONG,)


@pytest.mark.parametrize(
    "clip_ids",
    [[], [_SONG, _SONG], ["../account"], ["a" * 65], [""], [7]],
    ids=["empty", "duplicate", "path", "too-long", "blank", "number"],
)
async def test_clips_apex_cannot_store_are_unavailable(clip_ids: list[object]) -> None:
    body = {**fixture("creation"), "clip_ids": clip_ids}

    with capture_logs() as logs, pytest.raises(SunoUnavailable):
        await _json(body).client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)

    (event,) = [entry for entry in logs if entry["event"] == "suno.unexpected_answer"]
    assert event["path"] == "/audio"


@pytest.mark.parametrize("missing", ["id", "status"])
async def test_a_creation_answer_missing_a_field_is_unavailable(missing: str) -> None:
    body = fixture("creation")
    del body[missing]

    with pytest.raises(SunoUnavailable):
        await _json(body).client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)


# §5.3: by status and Suno's code / reason, never message text.
_CREATION_REFUSALS: list[tuple[str, int, dict[str, str], type[SunoError], str | None]] = [
    ("402", 402, {}, SunoInsufficientCredits, None),
    (
        "insufficient_credits",
        400,
        {"code": "insufficient_credits"},
        SunoInsufficientCredits,
        None,
    ),
    (
        "quota_exhausted",
        402,
        {"reason": "quota_exhausted", "code": "insufficient_credits"},
        SunoInsufficientCredits,
        None,
    ),
    (
        "plan_required",
        403,
        {"reason": "plan_required", "code": "feature_not_on_plan"},
        SunoFeatureNotOnPlan,
        None,
    ),
    ("feature_not_on_plan", 403, {"code": "feature_not_on_plan"}, SunoFeatureNotOnPlan, None),
    ("409", 409, {"code": "idempotency_conflict"}, SunoIdempotencyConflict, None),
    ("400-code", 400, {"code": "invalid_request"}, SunoRequestRefused, "invalid_request"),
    ("400-no-code", 400, {}, SunoRequestRefused, None),
    ("422-code", 422, {"code": "content_policy"}, SunoRequestRefused, "content_policy"),
    ("400-odd-code", 400, {"code": "Bad Code: Quiet Harbour"}, SunoRequestRefused, None),
    ("400-long-code", 400, {"code": "a" * 41}, SunoRequestRefused, None),
    ("403-unknown", 403, {"code": "forbidden"}, SunoRequestRefused, "forbidden"),
    # not guessed: no recorded code says which 400 names the model or an unready voice
    ("400-model-words", 400, {"error": "unknown model"}, SunoRequestRefused, None),
    ("429", 429, {}, SunoRateLimited, None),
    ("daily-limit", 429, {"code": "quota_exceeded"}, SunoRateLimited, None),
    ("500", 500, {"code": "feature_not_on_plan"}, SunoUnavailable, None),
    ("503", 503, {}, SunoUnavailable, None),
    ("404-no-voice", 404, {"code": "not_found"}, SunoUnavailable, None),
    ("405", 405, {}, SunoUnavailable, None),
    ("401", 401, {}, SunoUnauthorized, None),
    ("302", 302, {}, SunoUnavailable, None),
]


@pytest.mark.parametrize(
    ("status", "fields", "expected", "suno_code"),
    [case[1:] for case in _CREATION_REFUSALS],
    ids=[case[0] for case in _CREATION_REFUSALS],
)
async def test_each_refused_creation_maps_by_status_and_machine_fields(
    status: int, fields: dict[str, str], expected: type[SunoError], suno_code: str | None
) -> None:
    suno = _Suno(
        lambda _request: httpx.Response(
            status,
            json={"error": "do not read or log this: Quiet Harbour", **fields},
            headers={"Location": "https://elsewhere.example/"},
        )
    )

    with capture_logs() as logs, pytest.raises(SunoError) as caught:
        await suno.client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)

    assert type(caught.value) is expected
    assert len(suno.requests) == 1  # never retried here: the worker owns the retries
    if isinstance(caught.value, SunoRequestRefused):
        assert caught.value.suno_code == suno_code
        assert caught.value.detail == (None if suno_code is None else {"suno_code": suno_code})
    text = json.dumps(logs, default=str) + str(caught.value) + repr(caught.value)
    for private in _PRIVATE:
        assert private not in text, private


async def test_advanced_controls_plan_refusal_maps_to_feature_not_on_plan() -> None:
    suno = _json({"code": "feature_not_on_plan"}, status=403)

    with pytest.raises(SunoFeatureNotOnPlan):
        await suno.client.create_song(
            _TOKEN,
            SunoCreateBody(
                instrumental=False,
                controls=SunoCreateControls(weirdness=0.63),
            ),
            idempotency_key=_KEY,
        )


async def test_a_404_with_a_voice_in_the_request_is_an_unknown_voice() -> None:
    body = SunoCreateBody(instrumental=False, lyrics="la", voice_id="voice-1")

    with pytest.raises(SunoVoiceNotFound):
        await _json({"code": "not_found"}, status=404).client.create_song(
            _TOKEN, body, idempotency_key=_KEY
        )


async def test_a_rate_limited_creation_carries_retry_after() -> None:
    with pytest.raises(SunoRateLimited) as caught:
        await _json({}, status=429, headers={"Retry-After": "42"}).client.create_song(
            _TOKEN, _CUSTOM, idempotency_key=_KEY
        )

    assert caught.value.retry_after == 42


async def test_the_refused_token_is_the_error_the_account_service_retries() -> None:
    with pytest.raises(ProviderUnauthorizedError):
        await _json({}, status=401).client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("boom"), httpx.ReadTimeout("slow")],
    ids=["connect", "timeout"],
)
async def test_a_transport_failure_of_a_creation_is_unavailable(failure: Exception) -> None:
    def explode(_request: httpx.Request) -> httpx.Response:
        raise failure

    with pytest.raises(SunoUnavailable) as caught:
        await _Suno(explode).client.create_song(_TOKEN, _CUSTOM, idempotency_key=_KEY)

    assert caught.value.__cause__ is None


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


# ---------------------------------------------------------------------------
# the stream
# ---------------------------------------------------------------------------


_AUDIO = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(range(256)) * 8


def _audio_answer(status: int = 200, **headers: str) -> httpx.Response:
    values = {"Content-Type": "audio/mpeg", "Accept-Ranges": "bytes", **headers}
    return httpx.Response(status, content=_AUDIO, headers=values)


async def _read(body: AsyncIterator[bytes]) -> bytes:
    return b"".join([chunk async for chunk in body])


async def test_a_stream_passes_the_audio_and_its_headers_through() -> None:
    suno = _Suno(lambda _request: _audio_answer())

    async with suno.client.open_stream(_TOKEN, _SONG, range_header=None) as stream:
        data = await _read(stream.body)

    assert data == _AUDIO
    assert (stream.status_code, stream.content_type) == (200, "audio/mpeg")
    assert stream.content_length == len(_AUDIO)
    assert (stream.content_range, stream.accept_ranges) == (None, "bytes")
    (request,) = suno.requests
    assert str(request.url) == f"{_BASE}/audio/{_SONG}/stream"
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"
    assert request.headers["accept-encoding"] == "identity"
    assert "range" not in request.headers


async def test_a_range_is_forwarded_and_answered_partially() -> None:
    suno = _Suno(
        lambda _request: _audio_answer(206, **{"Content-Range": f"bytes 0-99/{len(_AUDIO)}"})
    )

    async with suno.client.open_stream(_TOKEN, _SONG, range_header="bytes=0-99") as stream:
        assert stream.status_code == 206
        assert stream.content_range == f"bytes 0-99/{len(_AUDIO)}"

    assert suno.requests[0].headers["range"] == "bytes=0-99"


async def test_a_song_id_cannot_change_the_stream_path() -> None:
    suno = _Suno(lambda _request: _audio_answer())

    async with suno.client.open_stream(_TOKEN, "../account?x=1", range_header=None):
        pass

    assert suno.requests[0].url.raw_path == b"/v0/audio/..%2Faccount%3Fx%3D1/stream"


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "text/html"},
        {"Content-Type": "application/json"},
        {"Content-Type": "audio/"},
        {"Content-Type": "audio/mpeg", "Content-Encoding": "gzip"},
        {},
    ],
    ids=["html", "json", "empty-subtype", "encoded", "none"],
)
async def test_anything_but_plain_audio_is_unavailable(headers: dict[str, str]) -> None:
    suno = _Suno(lambda _request: httpx.Response(200, content=b"x", headers=headers))

    with pytest.raises(SunoUnavailable):
        async with suno.client.open_stream(_TOKEN, _SONG, range_header=None):
            pytest.fail("a stream that is not audio must not open")


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, SunoUnauthorized),
        (404, SunoSongNotFound),
        (403, SunoUnavailable),
        (416, SunoUnavailable),
        (429, SunoRateLimited),
        (500, SunoUnavailable),
    ],
)
async def test_a_refused_stream_maps_before_any_byte(
    status: int, expected: type[SunoError]
) -> None:
    suno = _Suno(lambda _request: httpx.Response(status, json={}))

    with capture_logs() as logs, pytest.raises(expected):
        async with suno.client.open_stream(_TOKEN, _SONG, range_header=None):
            pytest.fail("a refused stream must not open")

    (call,) = [entry for entry in logs if entry["event"] == "suno.call"]
    assert (call["path"], call["status"]) == ("/audio/{id}/stream", status)
    assert _SONG not in json.dumps(logs, default=str)
    assert _TOKEN not in json.dumps(logs, default=str)


async def test_a_redirect_is_unavailable_without_configured_hosts() -> None:
    suno = _Suno(
        lambda _request: httpx.Response(302, headers={"Location": "https://cdn.suno.example/a"})
    )

    with pytest.raises(SunoUnavailable):
        async with suno.client.open_stream(_TOKEN, _SONG, range_header=None):
            pytest.fail("no redirect may be followed")

    assert len(suno.requests) == 1


async def test_an_allowed_redirect_is_followed_without_the_token() -> None:
    suno = _Suno(
        lambda _request: httpx.Response(302, headers={"Location": "https://cdn.suno.example/a"}),
        redirect_handler=lambda _request: _audio_answer(),
        redirect_suffixes=("suno.example",),
    )

    async with suno.client.open_stream(_TOKEN, _SONG, range_header="bytes=0-") as stream:
        assert await _read(stream.body) == _AUDIO

    (media,) = suno.media_requests
    assert str(media.url) == "https://cdn.suno.example/a"
    assert "authorization" not in media.headers
    assert "cookie" not in media.headers
    assert _TOKEN not in str(media.url) + str(dict(media.headers))
    assert media.headers["range"] == "bytes=0-"


@pytest.mark.parametrize(
    "location",
    [
        "http://cdn.suno.example/a",
        "https://evilsuno.example/a",
        "https://127.0.0.1/a",
        "https://user:pass@cdn.suno.example/a",
        "//attacker.example/a",
    ],
    ids=["http", "lookalike", "ip", "userinfo", "protocol-relative"],
)
async def test_a_redirect_that_breaks_the_host_rule_is_never_requested(location: str) -> None:
    suno = _Suno(
        lambda _request: httpx.Response(302, headers={"Location": location}),
        redirect_handler=lambda _request: _audio_answer(),
        redirect_suffixes=("suno.example",),
    )

    with pytest.raises(SunoUnavailable):
        async with suno.client.open_stream(_TOKEN, _SONG, range_header=None):
            pytest.fail("an unlawful hop must not open")

    assert suno.media_requests == []


async def test_a_media_hosts_refusal_never_looks_like_a_refused_token() -> None:
    suno = _Suno(
        lambda _request: httpx.Response(302, headers={"Location": "https://cdn.suno.example/a"}),
        redirect_handler=lambda _request: httpx.Response(401),
        redirect_suffixes=("suno.example",),
    )

    with pytest.raises(SunoUnavailable) as caught:
        async with suno.client.open_stream(_TOKEN, _SONG, range_header=None):
            pytest.fail("a refused hop must not open")

    assert not isinstance(caught.value, ProviderUnauthorizedError)


async def test_a_redirect_loop_ends() -> None:
    suno = _Suno(
        lambda _request: httpx.Response(302, headers={"Location": "https://cdn.suno.example/a"}),
        redirect_handler=lambda _request: httpx.Response(
            302, headers={"Location": "https://cdn.suno.example/a"}
        ),
        redirect_suffixes=("suno.example",),
    )

    with pytest.raises(SunoUnavailable):
        async with suno.client.open_stream(_TOKEN, _SONG, range_header=None):
            pytest.fail("a loop must not open")

    assert len(suno.media_requests) == 5


async def test_a_transfer_that_breaks_off_is_unavailable_and_quotes_nothing() -> None:
    async def broken() -> AsyncIterator[bytes]:
        yield b"ID3"
        raise httpx.ReadError(f"lost {_SONG}")

    suno = _Suno(
        lambda _request: httpx.Response(
            200, content=broken(), headers={"Content-Type": "audio/mpeg"}
        )
    )

    with capture_logs() as logs, pytest.raises(SunoUnavailable) as caught:
        async with suno.client.open_stream(_TOKEN, _SONG, range_header=None) as stream:
            await _read(stream.body)

    assert caught.value.__cause__ is None
    assert _SONG not in json.dumps(logs, default=str)
