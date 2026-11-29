"""Following a redirect of the audio stream, with **no credentials** (S2b, §5.4).

Suno's ``/audio/{id}/stream`` takes the user's token. Should it answer with a redirect (to a
media host), the token **never** follows: the hops are requested by a client that has no
``Authorization`` header, cookie or netrc entry to send, and every hop must pass the download
fetcher's own host rule (:func:`~src.integrations.suno.download.allowed_url`) against
``SUNO_STREAM_HOST_SUFFIXES``. Without configured suffixes no redirect is followed at all.

Only the caller's ``Range`` travels along. No URL is logged or put in an exception.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import structlog

from src.integrations.suno.download import (
    MAX_REDIRECTS,
    REDIRECT_STATUSES,
    UrlRefused,
    allowed_url,
)
from src.integrations.suno.errors import SunoUnavailable

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ["SunoStreamFetcher"]

logger = structlog.get_logger(__name__)


class SunoStreamFetcher:
    """Opens the media a stream redirect points at."""

    def __init__(self, http: httpx.AsyncClient, *, host_suffixes: Iterable[str]) -> None:
        """Args:
        http: A client with no cookies, no default auth and no redirect following.
        host_suffixes: Normalized host suffixes (``src.core.host_suffixes``) a hop may name.
        """
        self._http = http
        self._suffixes = tuple(host_suffixes)

    async def follow(
        self, origin: httpx.URL, location: str, *, range_header: str | None
    ) -> httpx.Response:
        """The first answer that is not a redirect, **open**: the caller reads and closes it.

        Args:
            origin: The URL that redirected (a relative ``location`` is resolved against it).
            location: Its ``Location`` header.
            range_header: The listener's ``Range``, forwarded to every hop.

        Raises:
            SunoUnavailable: A hop is not allowed, the chain is too long or a transfer failed.
        """
        headers = {"Accept": "audio/*", "Accept-Encoding": "identity"}
        if range_header is not None:
            headers["Range"] = range_header
        try:
            return await self._hops(origin, location, headers)
        except UrlRefused as exc:
            logger.warning("suno.stream_redirect_refused", reason=exc.reason)
            raise SunoUnavailable from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            # ``from None``: an httpx error can quote the URL.
            logger.warning("suno.stream_redirect_refused", reason=type(exc).__name__)
            raise SunoUnavailable from None

    async def _hops(
        self, origin: httpx.URL, location: str, headers: dict[str, str]
    ) -> httpx.Response:
        """Follow the chain; every hop passes the host rule before it is requested."""
        base, next_location = origin, location
        for _ in range(MAX_REDIRECTS):
            target = allowed_url(str(base.join(next_location)), self._suffixes)
            response = await self._http.send(
                self._http.build_request("GET", target, headers=headers), stream=True
            )
            if response.status_code not in REDIRECT_STATUSES:
                return response
            next_location = response.headers.get("location", "")
            base = target
            await response.aclose()
            if not next_location:
                raise UrlRefused("redirect_without_location")
        raise UrlRefused("too_many_redirects")
