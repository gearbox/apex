"""Fetching the file behind a download URL, with **no credentials** (SL-4).

The URL Suno issues is a short-lived link to its CDN, so it is fetched by a client that never has an
``Authorization`` header, a cookie or a netrc entry to send. Only ``https`` URLs whose host belongs
to a configured suffix (``SUNO_DOWNLOAD_HOST_SUFFIXES``) are requested: the first URL and **every
redirect hop**. A suffix matches on a label boundary (``suno.ai`` admits ``cdn1.suno.ai``, never
``evilsuno.ai``), and an IP address is never admitted.

The body is streamed and abandoned as soon as it passes the byte budget. Nothing is retried: an
expired link is replaced by asking Suno again. **The URL is never logged, stored or put in an
exception**, not even its host.
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import TYPE_CHECKING, Final

import httpx
import structlog

from src.core.host_suffixes import host_matches_suffixes
from src.integrations.suno.errors import SunoUnavailable

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    "DOWNLOAD_DEADLINE_S",
    "MAX_REDIRECTS",
    "REDIRECT_STATUSES",
    "SunoDownloadFetcher",
    "UrlRefused",
    "allowed_url",
]

logger = structlog.get_logger(__name__)

MAX_REDIRECTS: Final = 5
REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})
DOWNLOAD_DEADLINE_S: Final = 300.0
"""Wall-clock budget of one fetch, redirects included: the client's timeout bounds each read,
not a body that keeps trickling."""


class UrlRefused(Exception):
    """Why a fetch stopped; ``reason`` is a fixed word, safe to log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def allowed_url(url: str, host_suffixes: tuple[str, ...]) -> httpx.URL:
    """``url`` parsed, if a credential-free fetch may request it: ``https``, no user info, not an
    IP address, and a host under one of ``host_suffixes`` (matched on a label boundary). Checked
    on the first URL and on every redirect hop; the stream's redirects use the same rule.

    Raises:
        UrlRefused: The URL may not be requested.
        httpx.InvalidURL: It is not a URL.
    """
    parsed = httpx.URL(url)
    if parsed.scheme != "https":
        raise UrlRefused("not_https")
    if parsed.userinfo:
        # httpx would turn it into a Basic Authorization header.
        raise UrlRefused("userinfo")
    host = parsed.host.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise UrlRefused("ip_address_host")
    if not host_matches_suffixes(host, host_suffixes):
        raise UrlRefused("host_not_allowed")
    return parsed


class SunoDownloadFetcher:
    """Streams a download URL into memory under a byte budget."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        host_suffixes: Iterable[str],
        deadline_s: float = DOWNLOAD_DEADLINE_S,
    ) -> None:
        """Args:
        http: A client of its own (no cookies, no redirect following, no default auth).
        host_suffixes: Normalized host suffixes (``src.core.host_suffixes``); none admits
            nothing.
        deadline_s: Wall-clock budget of one fetch.
        """
        self._http = http
        self._suffixes = tuple(host_suffixes)
        self._deadline_s = deadline_s

    async def fetch(self, url: str, *, max_bytes: int) -> bytes:
        """The bytes behind ``url``.

        Raises:
            SunoUnavailable: A URL (or redirect target) is not allowed, the answer is not ``200``,
                the body passes ``max_bytes``, or the transfer fails or overruns its deadline.
        """
        started = time.monotonic()
        try:
            async with asyncio.timeout(self._deadline_s):
                data = await self._follow(url, max_bytes)
        except UrlRefused as exc:
            self._log_failure(exc.reason, started)
            raise SunoUnavailable from None
        except TimeoutError:
            self._log_failure("deadline", started)
            raise SunoUnavailable from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            # ``from None``: an httpx error can quote the URL.
            self._log_failure(type(exc).__name__, started)
            raise SunoUnavailable from None
        logger.info(
            "suno.download",
            size_bytes=len(data),
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        return data

    async def _follow(self, url: str, max_bytes: int) -> bytes:
        target = allowed_url(url, self._suffixes)
        for _ in range(MAX_REDIRECTS + 1):
            # Identity: the byte budget must bound what is received, not what it inflates to.
            async with self._http.stream(
                "GET", target, headers={"Accept": "*/*", "Accept-Encoding": "identity"}
            ) as response:
                if response.status_code in REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location:
                        raise UrlRefused("redirect_without_location")
                    target = allowed_url(str(target.join(location)), self._suffixes)
                    continue
                if response.status_code != httpx.codes.OK:
                    raise UrlRefused(f"status_{response.status_code}")
                return await self._read(response, max_bytes)
        raise UrlRefused("too_many_redirects")

    @staticmethod
    async def _read(response: httpx.Response, max_bytes: int) -> bytes:
        declared = response.headers.get("content-length", "")
        if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:
            raise UrlRefused("too_large")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > max_bytes:
                raise UrlRefused("too_large")
        return bytes(body)

    @staticmethod
    def _log_failure(reason: str, started: float) -> None:
        logger.warning(
            "suno.download_failed",
            reason=reason,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
