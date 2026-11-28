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

from src.integrations.suno.errors import SunoUnavailable

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["SunoDownloadFetcher", "parse_host_suffixes"]

logger = structlog.get_logger(__name__)

_MAX_REDIRECTS: Final = 5
_REDIRECT_STATUSES: Final = frozenset({301, 302, 303, 307, 308})
DOWNLOAD_DEADLINE_S: Final = 300.0
"""Wall-clock budget of one fetch, redirects included: the client's timeout bounds each read,
not a body that keeps trickling."""


def parse_host_suffixes(raw: str) -> tuple[str, ...]:
    """``SUNO_DOWNLOAD_HOST_SUFFIXES`` as normalized host names (comma-separated).

    A leading dot and a trailing dot are dropped, and names are lower-cased; blank entries are
    ignored.
    """
    return tuple(
        suffix for suffix in (part.strip().strip(".").lower() for part in raw.split(",")) if suffix
    )


class _Refused(Exception):
    """Why a fetch stopped; ``reason`` is a fixed word, safe to log."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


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
        host_suffixes: Normalized host suffixes (:func:`parse_host_suffixes`); none admits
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
        except _Refused as exc:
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
        target = self._allowed(url)
        for _ in range(_MAX_REDIRECTS + 1):
            # Identity: the byte budget must bound what is received, not what it inflates to.
            async with self._http.stream(
                "GET", target, headers={"Accept": "*/*", "Accept-Encoding": "identity"}
            ) as response:
                if response.status_code in _REDIRECT_STATUSES:
                    location = response.headers.get("location")
                    if not location:
                        raise _Refused("redirect_without_location")
                    target = self._allowed(str(target.join(location)))
                    continue
                if response.status_code != httpx.codes.OK:
                    raise _Refused(f"status_{response.status_code}")
                return await self._read(response, max_bytes)
        raise _Refused("too_many_redirects")

    def _allowed(self, url: str) -> httpx.URL:
        """``url`` parsed, if it may be requested."""
        parsed = httpx.URL(url)
        if parsed.scheme != "https":
            raise _Refused("not_https")
        if parsed.userinfo:
            # httpx would turn it into a Basic Authorization header.
            raise _Refused("userinfo")
        host = parsed.host.rstrip(".").lower()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise _Refused("ip_address_host")
        if not any(host == suffix or host.endswith(f".{suffix}") for suffix in self._suffixes):
            raise _Refused("host_not_allowed")
        return parsed

    @staticmethod
    async def _read(response: httpx.Response, max_bytes: int) -> bytes:
        declared = response.headers.get("content-length", "")
        if declared.isascii() and declared.isdigit() and int(declared) > max_bytes:
            raise _Refused("too_large")
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > max_bytes:
                raise _Refused("too_large")
        return bytes(body)

    @staticmethod
    def _log_failure(reason: str, started: float) -> None:
        logger.warning(
            "suno.download_failed",
            reason=reason,
            duration_ms=round((time.monotonic() - started) * 1000),
        )
