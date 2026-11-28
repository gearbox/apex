"""The credential-free fetch of a download URL (SL-4, prompt §7.2 step 6)."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import httpx
import pytest
from structlog.testing import capture_logs

from src.core.host_suffixes import is_host_suffix, parse_host_suffixes
from src.integrations.suno.download import SunoDownloadFetcher
from src.integrations.suno.errors import SunoUnavailable
from src.integrations.suno.transport import build_suno_http_client

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_URL = "https://cdn1.suno.example/f/song.mp3?Signature=do-not-log"
_BODY = b"ID3" + bytes(range(256)) * 8


class _Cdn:
    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler
        self.http = build_suno_http_client(timeout_s=5, transport=httpx.MockTransport(self._answer))

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    def fetcher(self, *suffixes: str, deadline_s: float = 5) -> SunoDownloadFetcher:
        return SunoDownloadFetcher(
            self.http, host_suffixes=suffixes or ("suno.example",), deadline_s=deadline_s
        )


def _serve(body: bytes = _BODY) -> _Cdn:
    return _Cdn(lambda _request: httpx.Response(200, content=body))


async def test_it_returns_the_bytes_and_sends_no_credentials() -> None:
    cdn = _serve()

    data = await cdn.fetcher().fetch(_URL, max_bytes=len(_BODY))

    assert data == _BODY
    (request,) = cdn.requests
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers
    assert request.headers["accept-encoding"] == "identity"


@pytest.mark.parametrize(
    "url",
    [
        "http://cdn1.suno.example/f.mp3",
        "ftp://cdn1.suno.example/f.mp3",
        "https://evilsuno.example/f.mp3",
        "https://suno.example.attacker.test/f.mp3",
        "https://attacker.test/?u=cdn1.suno.example",
        "https://user:pass@cdn1.suno.example/f.mp3",
        "https://127.0.0.1/f.mp3",
        "https://[::1]/f.mp3",
        "not a url",
        "",
    ],
)
async def test_a_url_that_is_not_allowed_is_never_requested(url: str) -> None:
    cdn = _serve()

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher().fetch(url, max_bytes=1024)

    assert cdn.requests == []


async def test_an_ip_address_is_refused_even_when_a_suffix_would_match_it() -> None:
    cdn = _serve()

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher("0.0.1").fetch("https://127.0.0.1/f.mp3", max_bytes=1024)

    assert cdn.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "https://suno.example/f.mp3",
        "https://CDN1.SUNO.EXAMPLE/f.mp3",
        "https://a.b.suno.example./f.mp3",
    ],
)
async def test_a_suffix_admits_the_name_and_its_subdomains(url: str) -> None:
    assert await _serve().fetcher().fetch(url, max_bytes=len(_BODY)) == _BODY


async def test_no_suffix_admits_nothing() -> None:
    cdn = _serve()

    with pytest.raises(SunoUnavailable):
        await SunoDownloadFetcher(cdn.http, host_suffixes=()).fetch(_URL, max_bytes=1024)

    assert cdn.requests == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ()),
        (" , ", ()),
        ("cdn1.suno.ai", ("cdn1.suno.ai",)),
        (" .Suno.AI., cdn.example ,", ("suno.ai", "cdn.example")),
    ],
)
def test_the_suffix_setting_is_normalized(raw: str, expected: tuple[str, ...]) -> None:
    assert parse_host_suffixes(raw) == expected


@pytest.mark.parametrize("suffix", ["suno.ai", "cdn1.suno.ai", "a-b.example.co.uk"])
def test_a_host_name_of_two_labels_or_more_is_a_suffix(suffix: str) -> None:
    assert is_host_suffix(suffix)


@pytest.mark.parametrize(
    "suffix",
    [
        "com",
        "localhost",
        "https://suno.ai",
        "suno.ai/path",
        "suno.ai:443",
        "*.suno.ai",
        "a b.ai",
        "-suno.ai",
        "10.0.0.1",
        "0.1",
    ],
)
def test_anything_broader_or_not_a_host_name_is_not(suffix: str) -> None:
    assert not is_host_suffix(suffix)


def _redirect_to(location: str, status: int = 302) -> _Cdn:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(status, headers={"Location": location})
        return httpx.Response(200, content=_BODY)

    return _Cdn(handler)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_to_an_allowed_host_is_followed(status: int) -> None:
    cdn = _redirect_to("https://edge.suno.example/final", status)

    data = await cdn.fetcher().fetch("https://cdn1.suno.example/start", max_bytes=len(_BODY))

    assert data == _BODY
    assert [str(r.url) for r in cdn.requests][-1] == "https://edge.suno.example/final"
    assert all("authorization" not in r.headers for r in cdn.requests)


async def test_a_relative_redirect_stays_on_the_same_host() -> None:
    cdn = _redirect_to("/final")

    await cdn.fetcher().fetch("https://cdn1.suno.example/start", max_bytes=len(_BODY))

    assert str(cdn.requests[-1].url) == "https://cdn1.suno.example/final"


@pytest.mark.parametrize(
    "location",
    [
        "https://attacker.test/final",
        "http://cdn1.suno.example/final",
        "//attacker.test/final",
        "https://169.254.169.254/latest/meta-data",
    ],
)
async def test_every_hop_is_checked(location: str) -> None:
    cdn = _redirect_to(location)

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher().fetch("https://cdn1.suno.example/start", max_bytes=len(_BODY))

    assert len(cdn.requests) == 1


async def test_an_endless_redirect_chain_stops() -> None:
    cdn = _Cdn(lambda _request: httpx.Response(302, headers={"Location": "/again"}))

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher().fetch(_URL, max_bytes=1024)

    assert len(cdn.requests) == 6


async def test_a_redirect_without_a_location_fails() -> None:
    with pytest.raises(SunoUnavailable):
        await _Cdn(lambda _request: httpx.Response(302)).fetcher().fetch(_URL, max_bytes=1024)


@pytest.mark.parametrize("status", [204, 206, 403, 404, 410, 500])
async def test_anything_but_200_fails_without_a_retry(status: int) -> None:
    cdn = _Cdn(lambda _request: httpx.Response(status))

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher().fetch(_URL, max_bytes=1024)

    assert len(cdn.requests) == 1


async def test_a_declared_length_over_the_budget_is_refused_before_reading() -> None:
    read: list[int] = []

    async def body() -> AsyncIterator[bytes]:
        read.append(1)
        yield b"x" * 10

    cdn = _Cdn(
        lambda _request: httpx.Response(200, headers={"Content-Length": "999999"}, content=body())
    )

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher().fetch(_URL, max_bytes=100)

    assert read == []


async def test_a_body_over_the_budget_is_abandoned_while_streaming() -> None:
    sent: list[int] = []

    async def body() -> AsyncIterator[bytes]:
        for index in range(1_000):
            sent.append(index)
            yield b"x" * 64

    cdn = _Cdn(lambda _request: httpx.Response(200, content=body()))

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher().fetch(_URL, max_bytes=256)

    assert len(sent) < 10


async def test_a_body_exactly_at_the_budget_is_accepted() -> None:
    assert len(await _serve(b"x" * 256).fetcher().fetch(_URL, max_bytes=256)) == 256


async def test_a_trickling_body_hits_the_deadline() -> None:
    async def body() -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.01)
            yield b"x"

    cdn = _Cdn(lambda _request: httpx.Response(200, content=body()))

    with pytest.raises(SunoUnavailable):
        await cdn.fetcher(deadline_s=0.05).fetch(_URL, max_bytes=10_000_000)


@pytest.mark.parametrize("fails", ["transport", "status", "host", "ok"])
async def test_the_url_is_never_logged_or_raised(fails: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if fails == "transport":
            raise httpx.ConnectError(f"cannot reach {request.url}")
        return httpx.Response(200 if fails == "ok" else 403, content=b"abc")

    cdn = _Cdn(handler)
    url = _URL if fails != "host" else "https://attacker.test/do-not-log"

    with capture_logs() as logs:
        try:
            await cdn.fetcher().fetch(url, max_bytes=1024)
        except SunoUnavailable as exc:
            assert exc.__suppress_context__
            assert "suno.example" not in str(exc) + repr(exc)

    text = json.dumps(logs, default=str)
    for private in ("do-not-log", "suno.example", "attacker.test", "Signature"):
        assert private not in text, private


async def test_no_cookie_set_by_a_hop_reaches_the_next_one() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(
                302, headers={"Location": "/final", "Set-Cookie": "cdn=1; Path=/"}
            )
        return httpx.Response(200, content=b"ok")

    cdn = _Cdn(handler)

    await cdn.fetcher().fetch("https://cdn1.suno.example/start", max_bytes=10)

    assert "cookie" not in cdn.requests[-1].headers
