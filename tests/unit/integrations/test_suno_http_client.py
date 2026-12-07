"""The Suno REST adapter against the recorded response shapes (SL-1, SL-8, SL-11.7).

The fixtures in ``tests/fixtures/suno/`` are the shapes recorded from Suno on 2026-11-28 with every
text replaced (see ``src/integrations/suno/wire.py`` for where each one comes from).
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from structlog.testing import capture_logs

from src.core.external_providers import ProviderUnauthorizedError
from src.integrations.suno.errors import (
    SunoAccessNotEnabled,
    SunoDownloadNotAllowed,
    SunoError,
    SunoInsufficientCredits,
    SunoInsufficientScope,
    SunoRateLimited,
    SunoSongNotFound,
    SunoUnauthorized,
    SunoUnavailable,
)
from src.integrations.suno.http_client import HttpSunoClient, _Operation
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "suno"
_BASE = "https://api.suno.com/v0"
_TOKEN = "secret-access-token-3f9c1a"
_SONG = "7c1d2e3f-8a9b-4c0d-9e1f-2a3b4c5d6e7f"


def fixture(name: str) -> Any:
    return json.loads((_FIXTURES / f"{name}.json").read_text())


class _Suno:
    """A scripted Suno: every request is recorded and answered by ``handler``."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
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


# ---------------------------------------------------------------------------
# Each method decodes its recorded shape
# ---------------------------------------------------------------------------


async def test_list_songs_decodes_the_recorded_library_page() -> None:
    suno = _json(fixture("library"))

    page = await suno.client.list_songs(_TOKEN, cursor=None, limit=20)

    without, with_lyrics = page.items
    assert (without.lyrics, without.style, without.negative_style) == (None, None, None)
    assert without.duration_s == 259.76
    assert with_lyrics.id == _SONG
    assert with_lyrics.title == "Harbour Lights"
    assert with_lyrics.status == "complete"
    assert with_lyrics.created_at == datetime(2026, 11, 26, 9, 30, tzinfo=UTC)
    assert with_lyrics.image_url == "https://cdn.suno.example/covers/7c1d2e3f.jpeg"
    assert with_lyrics.lyrics is not None
    assert with_lyrics.lyrics.startswith("[Verse]\n")
    assert with_lyrics.style == "slow folk, 80 BPM, brushed drums"
    assert page.next_cursor == "eyJmaXh0dXJlIjoibmV4dC1wYWdlLWN1cnNvciJ9"
    (request,) = suno.requests
    assert request.method == "GET"
    assert str(request.url) == f"{_BASE}/library?limit=20"
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"


async def test_list_songs_sends_the_cursor_and_reads_the_last_page() -> None:
    suno = _json({"items": [], "next_cursor": None})

    page = await suno.client.list_songs(_TOKEN, cursor="abc+/=", limit=1)

    assert page.items == ()
    assert page.next_cursor is None
    assert dict(suno.requests[0].url.params) == {"limit": "1", "cursor": "abc+/="}


async def test_an_empty_next_cursor_means_there_is_no_next_page() -> None:
    page = await _json({"items": [], "next_cursor": ""}).client.list_songs(
        _TOKEN, cursor=None, limit=5
    )

    assert page.next_cursor is None


async def test_get_song_reads_the_same_clip_object_as_a_library_item() -> None:
    suno = _json(fixture("audio"))

    song = await suno.client.get_song(_TOKEN, _SONG)

    listed = (await _json(fixture("library")).client.list_songs(_TOKEN, cursor=None, limit=2)).items
    assert song == listed[1]
    assert song.options.max_mode is False
    assert song.options.model == "v6"
    assert str(suno.requests[0].url) == f"{_BASE}/audio/{_SONG}"


async def test_song_options_map_controls_model_and_max_mode() -> None:
    body = fixture("audio")
    body["metadata"].update(
        {
            "model": "v6-wild",
            "controls": {"style_influence": 0.86, "weirdness": 0.63, "variety": 1},
            "max_mode": True,
        }
    )

    song = await _json(body).client.get_song(_TOKEN, _SONG)

    assert (
        song.options.model,
        song.options.weirdness,
        song.options.style_influence,
        song.options.variety,
        song.options.max_mode,
    ) == ("v6-wild", 0.63, 0.86, 1, True)


@pytest.mark.parametrize(
    ("field", "value", "log_field", "option", "expected"),
    [
        ("model", 6, "model", "model", None),
        ("weirdness", "0.5", "weirdness", "weirdness", None),
        ("variety", True, "variety", "variety", None),
        ("max_mode", "true", "max_mode", "max_mode", False),
        ("controls", [], "controls", "controls", (None, None, None)),
        ("controls", "x", "controls", "controls", (None, None, None)),
    ],
)
async def test_an_odd_option_never_refuses_the_library_page(
    field: str, value: object, log_field: str, option: str, expected: object
) -> None:
    body = fixture("library")
    metadata = body["items"][1]["metadata"]
    if field in {"weirdness", "variety"}:
        metadata["controls"] = {"style_influence": 0.6, "weirdness": 0.4, "variety": 1}
        metadata["controls"][field] = value
    else:
        metadata[field] = value

    with capture_logs() as logs:
        page = await _json(body).client.list_songs(_TOKEN, cursor=None, limit=20)

    assert len(page.items) == 2
    song_options = page.items[1].options
    if option == "controls":
        assert (
            song_options.weirdness,
            song_options.style_influence,
            song_options.variety,
        ) == expected
    elif field in {"weirdness", "variety"}:
        assert getattr(song_options, option) is None
        assert song_options.style_influence == 0.6
        assert song_options.weirdness == (None if field == "weirdness" else 0.4)
        assert song_options.variety == (None if field == "variety" else 1)
    else:
        assert getattr(song_options, option) == expected
    (event,) = [entry for entry in logs if entry["event"] == "suno.song.option_dropped"]
    assert set(event) == {"event", "log_level", "field"}
    assert event["field"] == log_field


async def test_get_song_drops_an_odd_option_type() -> None:
    body = fixture("audio")
    body["metadata"]["model"] = 6

    with capture_logs() as logs:
        song = await _json(body).client.get_song(_TOKEN, _SONG)

    assert song.options.model is None
    (event,) = [entry for entry in logs if entry["event"] == "suno.song.option_dropped"]
    assert set(event) == {"event", "log_level", "field"}
    assert event["field"] == "model"


async def test_missing_model_and_variety_are_not_inferred() -> None:
    body = fixture("audio")
    body["metadata"]["controls"] = {"style_influence": 0.89, "weirdness": 0.63}
    body["metadata"].pop("model", None)
    body["metadata"].pop("max_mode", None)

    with capture_logs() as logs:
        song = await _json(body).client.get_song(_TOKEN, _SONG)

    assert song.options.model is None
    assert song.options.variety is None
    assert song.options.max_mode is False
    assert not any(entry["event"] == "suno.song.option_dropped" for entry in logs)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model", "SECRET Invalid Model"),
        ("weirdness", 1.01),
        ("style_influence", -0.01),
        ("variety", 5),
        ("variety", 1.5),
    ],
)
async def test_invalid_song_option_is_dropped_and_logged_by_field_only(
    field: str, value: object
) -> None:
    body = fixture("audio")
    body["metadata"]["model"] = "v6"
    body["metadata"]["controls"] = {
        "style_influence": 0.8,
        "weirdness": 0.6,
        "variety": 1,
    }
    if field == "model":
        body["metadata"][field] = value
    else:
        body["metadata"]["controls"][field] = value

    with capture_logs() as logs:
        song = await _json(body).client.get_song(_TOKEN, _SONG)

    (event,) = [entry for entry in logs if entry["event"] == "suno.song.option_dropped"]
    assert set(event) == {"event", "log_level", "field"}
    assert event["field"] == field
    assert getattr(song.options, field) is None
    assert value.__str__() not in json.dumps(logs, default=str)


async def test_a_negative_style_is_read_when_suno_sends_one() -> None:
    body = fixture("audio")
    body["metadata"]["negative_style"] = "autotune, trap hats"

    song = await _json(body).client.get_song(_TOKEN, _SONG)

    assert song.negative_style == "autotune, trap hats"


async def test_an_unfinished_clip_may_have_no_duration_yet() -> None:
    body = fixture("audio")
    body["status"] = "streaming"
    del body["metadata"]["duration"]

    song = await _json(body).client.get_song(_TOKEN, _SONG)

    assert (song.status, song.duration_s) == ("streaming", None)


async def test_a_cover_that_is_not_https_is_not_passed_on() -> None:
    body = fixture("audio")
    body["cover_image_url"] = "javascript:alert(1)"

    song = await _json(body).client.get_song(_TOKEN, _SONG)

    assert song.image_url is None


async def test_a_song_id_cannot_add_a_path_segment_or_a_query() -> None:
    suno = _json(fixture("audio"))

    await suno.client.get_song(_TOKEN, "../account?x=1")

    assert suno.requests[0].url.raw_path == b"/v0/audio/..%2Faccount%3Fx%3D1"


async def test_get_lyrics_alignment_decodes_the_recorded_unavailable_answer() -> None:
    suno = _json(fixture("alignment_unavailable"))

    alignment = await suno.client.get_lyrics_alignment(_TOKEN, _SONG)

    assert (alignment.status, alignment.words) == ("unavailable", ())
    assert str(suno.requests[0].url) == f"{_BASE}/audio/{_SONG}/lyrics-alignment"


async def test_get_lyrics_alignment_decodes_aligned_pieces() -> None:
    alignment = await _json(fixture("alignment_complete")).client.get_lyrics_alignment(
        _TOKEN, _SONG
    )

    assert alignment.status == "complete"
    assert len(alignment.words) == 29
    assert (alignment.words[13].text, alignment.words[13].success) == (".\nI", True)
    inferred = [word.text for word in alignment.words if not word.success]
    assert inferred == [" over"]


async def test_request_download_posts_the_format_and_decodes_the_recorded_answer() -> None:
    suno = _json(fixture("download_ok"))

    download = await suno.client.request_download(_TOKEN, _SONG, fmt="mp3", confirm=False)

    assert download.status == "ok"
    assert download.format == "mp3"
    assert download.url is not None
    assert download.url.startswith("https://downloads.suno.example/f/")
    assert download.expires_at == datetime(2026, 11, 28, 19, 43, tzinfo=UTC)
    (request,) = suno.requests
    assert request.method == "POST"
    assert str(request.url) == f"{_BASE}/audio/{_SONG}/download"
    assert json.loads(request.content) == {"format": "mp3"}


async def test_confirm_is_sent_only_when_the_user_approved_the_credit() -> None:
    suno = _json(fixture("download_ok"))

    await suno.client.request_download(_TOKEN, _SONG, fmt="wav", confirm=True)

    assert json.loads(suno.requests[0].content) == {"format": "wav", "confirm": True}


@pytest.mark.parametrize("status", ["processing", "requires_credit"])
async def test_the_other_download_answers_need_only_their_status(status: str) -> None:
    download = await _json({"status": status}).client.request_download(
        _TOKEN, _SONG, fmt="mp3", confirm=False
    )

    assert (download.status, download.url) == (status, None)


async def test_the_download_url_is_not_in_the_values_repr() -> None:
    download = await _json(fixture("download_ok")).client.request_download(
        _TOKEN, _SONG, fmt="mp3", confirm=False
    )
    song = await _json(fixture("audio")).client.get_song(_TOKEN, _SONG)

    assert "downloads.suno.example" not in repr(download)
    assert "harbour" not in repr(song).lower()


# ---------------------------------------------------------------------------
# Unexpected shapes fail loud and log the path template only
# ---------------------------------------------------------------------------


def _without(name: str, *path: str) -> Any:
    body = fixture(name)
    target = body
    for key in path[:-1]:
        target = target[int(key)] if key.isdigit() else target[key]
    del target[path[-1]]
    return body


def _with(name: str, value: object, *path: str) -> Any:
    body = copy.deepcopy(fixture(name))
    target = body
    for key in path[:-1]:
        target = target[int(key)] if key.isdigit() else target[key]
    target[path[-1]] = value
    return body


async def _library(suno: _Suno) -> object:
    return await suno.client.list_songs(_TOKEN, cursor=None, limit=5)


async def _song(suno: _Suno) -> object:
    return await suno.client.get_song(_TOKEN, _SONG)


async def _alignment(suno: _Suno) -> object:
    return await suno.client.get_lyrics_alignment(_TOKEN, _SONG)


async def _download(suno: _Suno) -> object:
    return await suno.client.request_download(_TOKEN, _SONG, fmt="mp3", confirm=False)


_BAD_SHAPES = [
    ("library-no-next-cursor", _library, _without("library", "next_cursor"), "/library"),
    ("library-no-title", _library, _without("library", "items", "1", "title"), "/library"),
    (
        "library-complete-no-duration",
        _library,
        _without("library", "items", "0", "metadata", "duration"),
        "/library",
    ),
    ("library-numeric-id", _library, _with("library", 7, "items", "0", "id"), "/library"),
    ("song-no-metadata", _song, _without("audio", "metadata"), "/audio/{id}"),
    ("song-no-lyrics-key", _song, _without("audio", "metadata", "lyrics"), "/audio/{id}"),
    ("song-no-style-key", _song, _without("audio", "metadata", "style"), "/audio/{id}"),
    (
        "song-naive-created-at",
        _song,
        _with("audio", "2026-11-26T09:30:00", "created_at"),
        "/audio/{id}",
    ),
    ("song-duration-as-text", _song, _with("audio", "92.4", "metadata", "duration"), "/audio/{id}"),
    (
        "alignment-unknown-status",
        _alignment,
        _with("alignment_complete", "queued", "status"),
        "/audio/{id}/lyrics-alignment",
    ),
    (
        "alignment-no-words",
        _alignment,
        _without("alignment_unavailable", "words"),
        "/audio/{id}/lyrics-alignment",
    ),
    (
        "alignment-word-without-success",
        _alignment,
        _without("alignment_complete", "words", "0", "success"),
        "/audio/{id}/lyrics-alignment",
    ),
    (
        "download-unknown-status",
        _download,
        _with("download_ok", "queued", "status"),
        "/audio/{id}/download",
    ),
    ("download-ok-without-url", _download, _without("download_ok", "url"), "/audio/{id}/download"),
    ("download-ok-empty-url", _download, _with("download_ok", "", "url"), "/audio/{id}/download"),
    (
        "download-ok-without-expiry",
        _download,
        _without("download_ok", "expires_at"),
        "/audio/{id}/download",
    ),
    (
        "download-ok-without-format",
        _download,
        _without("download_ok", "format"),
        "/audio/{id}/download",
    ),
]


@pytest.mark.parametrize(
    ("call", "body", "template"),
    [case[1:] for case in _BAD_SHAPES],
    ids=[case[0] for case in _BAD_SHAPES],
)
async def test_an_unexpected_shape_is_unavailable_and_logs_the_path_template_only(
    call: Callable[[_Suno], Awaitable[object]], body: Any, template: str
) -> None:
    suno = _json(body)

    with capture_logs() as logs, pytest.raises(SunoUnavailable) as caught:
        await call(suno)

    (event,) = [entry for entry in logs if entry["event"] == "suno.unexpected_answer"]
    assert event["path"] == template
    assert event["error_path"].startswith("$")
    text = json.dumps(logs, default=str) + repr(caught.value) + str(caught.value)
    for private in (_SONG, _TOKEN, "harbour", "Harbour", "queued", "downloads.suno.example"):
        assert private not in text, private
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__ or caught.value.__context__ is None


@pytest.mark.parametrize("content", [b"<html>nope</html>", b"", b'{"status": "ok"'])
async def test_a_body_that_is_not_json_is_unavailable(content: bytes) -> None:
    suno = _Suno(lambda _request: httpx.Response(200, content=content))

    with capture_logs() as logs, pytest.raises(SunoUnavailable):
        await suno.client.get_song(_TOKEN, _SONG)

    (event,) = [entry for entry in logs if entry["event"] == "suno.unexpected_answer"]
    assert (event["path"], event["error_path"]) == ("/audio/{id}", "$")


# ---------------------------------------------------------------------------
# SL-8: the error table - status plus code / reason, never message text
# ---------------------------------------------------------------------------

_TABLE: list[
    tuple[str, Callable[[_Suno], Awaitable[object]], int, dict[str, str], type[SunoError]]
] = [
    ("404", _song, 404, {}, SunoSongNotFound),
    (
        "not_found",
        _download,
        404,
        {"code": "not_found", "reason": "invalid_asset"},
        SunoSongNotFound,
    ),
    ("invalid_asset-400", _alignment, 400, {"reason": "invalid_asset"}, SunoSongNotFound),
    (
        "plan_required",
        _download,
        403,
        {"reason": "plan_required", "code": "feature_not_on_plan"},
        SunoDownloadNotAllowed,
    ),
    (
        "no_permission",
        _download,
        403,
        {"reason": "no_permission", "code": "forbidden"},
        SunoDownloadNotAllowed,
    ),
    ("forbidden", _download, 403, {"code": "forbidden"}, SunoDownloadNotAllowed),
    (
        "insufficient_scope-code",
        _library,
        403,
        {"code": "insufficient_scope"},
        SunoInsufficientScope,
    ),
    (
        "insufficient_scope-reason",
        _library,
        403,
        {"reason": "insufficient_scope"},
        SunoInsufficientScope,
    ),
    ("library-403", _library, 403, {}, SunoAccessNotEnabled),
    ("library-403-with-code", _library, 403, {"code": "forbidden"}, SunoAccessNotEnabled),
    ("download-403-unknown", _download, 403, {"code": "something_new"}, SunoUnavailable),
    ("song-403", _song, 403, {"code": "forbidden"}, SunoUnavailable),
    ("402", _download, 402, {}, SunoInsufficientCredits),
    (
        "quota_exhausted",
        _download,
        402,
        {"reason": "quota_exhausted", "code": "insufficient_credits"},
        SunoInsufficientCredits,
    ),
    ("429", _library, 429, {}, SunoRateLimited),
    (
        "rate_limited",
        _download,
        429,
        {"reason": "rate_limited", "code": "rate_limited"},
        SunoRateLimited,
    ),
    (
        "daily_limit",
        _download,
        429,
        {"reason": "daily_limit_exceeded", "code": "quota_exceeded"},
        SunoRateLimited,
    ),
    ("500", _song, 500, {"code": "not_found"}, SunoUnavailable),
    ("502", _library, 502, {}, SunoUnavailable),
    ("503", _download, 503, {}, SunoUnavailable),
    (
        "400-format",
        _download,
        400,
        {"reason": "invalid_format", "code": "invalid_request"},
        SunoUnavailable,
    ),
    ("library-404", _library, 404, {"code": "not_found"}, SunoUnavailable),
    ("302-is-not-followed", _song, 302, {}, SunoUnavailable),
    ("401", _song, 401, {}, SunoUnauthorized),
]


@pytest.mark.parametrize(
    ("call", "status", "fields", "expected"),
    [case[1:] for case in _TABLE],
    ids=[case[0] for case in _TABLE],
)
async def test_each_refusal_maps_by_status_and_machine_fields(
    call: Callable[[_Suno], Awaitable[object]],
    status: int,
    fields: dict[str, str],
    expected: type[SunoError],
) -> None:
    body = {"error": "do not read or log this message: Harbour Lights", **fields}
    suno = _Suno(
        lambda _request: httpx.Response(
            status, json=body, headers={"Location": "https://elsewhere.example/"}
        )
    )

    with capture_logs() as logs, pytest.raises(SunoError) as caught:
        await call(suno)

    assert type(caught.value) is expected
    assert len(suno.requests) == 1  # no retry, and no redirect followed
    assert "Harbour" not in json.dumps(logs, default=str) + str(caught.value)


async def test_the_message_text_never_decides() -> None:
    body = {"error": "not_found rate_limited insufficient_credits plan_required"}

    with pytest.raises(SunoUnavailable):
        await _download(_json(body, status=409))


@pytest.mark.parametrize("operation", list(_Operation))
async def test_insufficient_scope_on_every_operation(operation: _Operation) -> None:
    suno = _json(
        {"reason": "insufficient_scope"},
        status=403,
        headers={"x-request-id": "abcd1234-5678"},
    )
    with capture_logs() as logs, pytest.raises(SunoInsufficientScope):
        if operation is _Operation.STREAM:
            async with suno.client.open_stream(_TOKEN, _SONG, range_header=None):
                pass
        else:
            await suno.client._call_with_headers(
                _TOKEN,
                operation,
                dict,
                song_id=_SONG,
                json={} if operation in {_Operation.CREATE, _Operation.DOWNLOAD} else None,
            )
    event = next(entry for entry in logs if entry["event"] == "suno.call")
    assert event["suno_code"] is None
    assert event["suno_reason"] == "insufficient_scope"
    assert event["suno_request_id"] == "abcd1234-5678"
    assert "lacks a required" not in str(logs)


async def test_refusal_logs_reject_malformed_machine_fields() -> None:
    suno = _json(
        {
            "code": "Bad Code!",
            "reason": "Bad Reason!",
            "error": "lacks a required secret",
        },
        status=403,
        headers={"x-request-id": "not-an-id"},
    )
    with capture_logs() as logs, pytest.raises(SunoAccessNotEnabled):
        await _library(suno)
    event = next(entry for entry in logs if entry["event"] == "suno.call")
    assert event["suno_code"] is None
    assert event["suno_reason"] is None
    assert event["suno_request_id"] is None
    assert "lacks a required" not in str(logs)


@pytest.mark.parametrize("content", [b"", b"<html/>", b"[1]", b'{"code": 7}'])
async def test_a_refusal_without_a_readable_body_maps_by_status(content: bytes) -> None:
    suno = _Suno(lambda _request: httpx.Response(404, content=content))

    with pytest.raises(SunoSongNotFound):
        await _song(suno)


async def test_the_unauthorized_error_is_the_one_the_account_service_retries() -> None:
    with pytest.raises(ProviderUnauthorizedError):
        await _song(_json({}, status=401))


@pytest.mark.parametrize(
    ("header", "expected"),
    [(None, 60), ("12", 12), (" 90 ", 90), ("0", 1), ("999999999", 86_400), ("soon", 60)],
)
async def test_retry_after_comes_from_sunos_header_else_sixty(
    header: str | None, expected: int
) -> None:
    headers = {} if header is None else {"Retry-After": header}

    with pytest.raises(SunoRateLimited) as caught:
        await _library(_json({}, status=429, headers=headers))

    assert caught.value.retry_after == expected


async def test_retry_after_as_a_date_is_the_time_until_then() -> None:
    reset = format_datetime(datetime.now(UTC) + timedelta(seconds=600), usegmt=True)

    with pytest.raises(SunoRateLimited) as caught:
        await _library(_json({}, status=429, headers={"Retry-After": reset}))

    assert caught.value.retry_after is not None
    assert 590 <= caught.value.retry_after <= 600


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("boom https://api.suno.com/v0/audio/secret-song"),
        httpx.ReadTimeout("slow"),
        httpx.RemoteProtocolError("bad"),
    ],
    ids=["connect", "timeout", "protocol"],
)
async def test_a_transport_failure_is_unavailable_with_no_chained_cause(
    failure: Exception,
) -> None:
    def explode(_request: httpx.Request) -> httpx.Response:
        raise failure

    with capture_logs() as logs, pytest.raises(SunoUnavailable) as caught:
        await _song(_Suno(explode))

    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    assert "secret-song" not in json.dumps(logs, default=str)


async def test_a_token_that_cannot_be_a_header_is_not_quoted_anywhere() -> None:
    bad = f"{_TOKEN}é\n"
    suno = _json(fixture("audio"))

    with capture_logs() as logs, pytest.raises(SunoUnavailable) as caught:
        await suno.client.get_song(bad, _SONG)

    assert caught.value.__suppress_context__
    assert _TOKEN not in json.dumps(logs, default=str) + str(caught.value)


# ---------------------------------------------------------------------------
# Logs: the call, its template and its outcome - nothing of the user's
# ---------------------------------------------------------------------------


async def test_a_call_logs_its_template_status_and_duration_only() -> None:
    with capture_logs() as logs:
        await _download(_json(fixture("download_ok")))

    (event,) = [entry for entry in logs if entry["event"] == "suno.call"]
    assert set(event) == {"event", "log_level", "method", "path", "status", "duration_ms", "error"}
    assert (event["method"], event["path"], event["status"], event["error"]) == (
        "POST",
        "/audio/{id}/download",
        200,
        None,
    )
    text = json.dumps(logs, default=str)
    for private in (_TOKEN, _SONG, "downloads.suno.example", "fixture-signature"):
        assert private not in text, private


async def test_no_cookie_from_one_answer_travels_to_the_next_request() -> None:
    """One client serves every user: whatever Suno sets must not reach another user's call."""
    suno = _Suno(
        lambda _request: httpx.Response(
            200, json=fixture("audio"), headers={"Set-Cookie": "session=user-one; Path=/"}
        )
    )

    await _song(suno)
    await _song(suno)

    assert "cookie" not in suno.requests[1].headers
    assert len(suno.http.cookies.jar) == 0


@pytest.mark.parametrize("name", ["analysis_complete", "analysis_processing"])
async def test_analysis_decodes(name: str) -> None:
    suno = _json(fixture(name))
    analysis = await suno.client.get_analysis(_TOKEN, _SONG)
    assert str(suno.requests[0].url) == f"{_BASE}/audio/{_SONG}/analysis"
    assert analysis.key is None
    if name == "analysis_complete":
        assert (analysis.status, analysis.bpm, analysis.time_signature) == ("complete", 68.1, 4)
        assert analysis.beats[-1].bar_position == 5
        assert analysis.sections[-1].label == "Verse"
    else:
        assert (analysis.status, analysis.beats, analysis.sections) == ("processing", (), ())


async def test_analysis_can_return_just_beats_while_processing() -> None:
    """The beats bring the tempo and meter; the duration only arrives with the sections."""
    suno = _json(fixture("analysis_beats_only"))
    analysis = await suno.client.get_analysis(_TOKEN, _SONG)
    assert (analysis.status, analysis.bpm, analysis.time_signature) == ("processing", 68.1, 4)
    assert len(analysis.beats) == 8
    assert (analysis.sections, analysis.duration_s) == ((), None)


async def test_analysis_rejects_an_unknown_status() -> None:
    with pytest.raises(SunoUnavailable):
        await _json({"status": "waiting"}).client.get_analysis(_TOKEN, _SONG)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (401, SunoUnauthorized),
        (404, SunoSongNotFound),
        (429, SunoRateLimited),
        (503, SunoUnavailable),
    ],
)
async def test_analysis_maps_suno_errors(status: int, error: type[SunoError]) -> None:
    with pytest.raises(error):
        await _json({}, status).client.get_analysis(_TOKEN, _SONG)
