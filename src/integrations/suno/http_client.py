"""The REST adapter: :class:`~src.integrations.suno.port.SunoClientPort` over ``/v0``.

Errors are decided by the HTTP status and Suno's ``code`` / ``reason`` fields, never by message
text (SL-8). Nothing is retried here: the one retry after a 401 belongs to the account service, and
the download ``POST`` is never retried.

Logs carry the event ``suno.call``, the path **template**, the status, the duration and our own
error code. Never a song id, a title, a URL, a token or anything Suno answered.
"""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final, NoReturn
from urllib.parse import quote

import httpx
import msgspec
import structlog

from src.integrations.suno.errors import (
    DEFAULT_RATE_LIMIT_RETRY_AFTER_S,
    SunoAccessNotEnabled,
    SunoDownloadNotAllowed,
    SunoError,
    SunoInsufficientCredits,
    SunoRateLimited,
    SunoSongNotFound,
    SunoUnauthorized,
    SunoUnavailable,
)
from src.integrations.suno.port import (
    SongPage,
    SunoAlignment,
    SunoDownload,
    SunoSong,
    SunoWord,
)
from src.integrations.suno.wire import (
    WireAlignment,
    WireDownload,
    WireErrorBody,
    WireLibraryPage,
    WireSong,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.integrations.suno.port import DownloadFormat

__all__ = ["HttpSunoClient"]

logger = structlog.get_logger(__name__)

_RATE_LIMIT_MARKERS: Final = frozenset({"rate_limited", "quota_exceeded", "daily_limit_exceeded"})
_CREDIT_MARKERS: Final = frozenset({"insufficient_credits", "quota_exhausted"})
_NOT_FOUND_MARKERS: Final = frozenset({"not_found", "invalid_asset"})
_DOWNLOAD_REFUSED_MARKERS: Final = frozenset(
    {"plan_required", "no_permission", "feature_not_on_plan", "forbidden"}
)
_MAX_RETRY_AFTER_S: Final = 86_400
_ERROR_PATH: Final = re.compile(r" - at `(\$[^`]*)`$")


class _Operation(StrEnum):
    """Which call was made: the same status means different things on different paths."""

    LIBRARY = "library"
    SONG = "song"
    ALIGNMENT = "alignment"
    DOWNLOAD = "download"


_TEMPLATES: Final[Mapping[_Operation, str]] = {
    _Operation.LIBRARY: "/library",
    _Operation.SONG: "/audio/{id}",
    _Operation.ALIGNMENT: "/audio/{id}/lyrics-alignment",
    _Operation.DOWNLOAD: "/audio/{id}/download",
}


class HttpSunoClient:
    """Suno's REST API ``/v0`` over one shared ``httpx`` client (the process owns and closes it)."""

    def __init__(self, http: httpx.AsyncClient, *, base_url: str) -> None:
        """Args:
        http: From :func:`~src.integrations.suno.transport.build_suno_http_client`.
        base_url: ``SUNO_API_BASE_URL``, e.g. ``https://api.suno.com/v0``.
        """
        self._http = http
        self._base_url = base_url.rstrip("/")

    async def list_songs(self, token: str, *, cursor: str | None, limit: int) -> SongPage:
        params: dict[str, str | int] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        page = await self._call(token, _Operation.LIBRARY, WireLibraryPage, params=params)
        return SongPage(
            items=tuple(self._song(item, _Operation.LIBRARY) for item in page.items),
            next_cursor=page.next_cursor or None,
        )

    async def get_song(self, token: str, song_id: str) -> SunoSong:
        wire = await self._call(token, _Operation.SONG, WireSong, song_id=song_id)
        return self._song(wire, _Operation.SONG)

    async def get_lyrics_alignment(self, token: str, song_id: str) -> SunoAlignment:
        wire = await self._call(token, _Operation.ALIGNMENT, WireAlignment, song_id=song_id)
        return SunoAlignment(
            status=wire.status,
            words=tuple(
                SunoWord(
                    text=word.word,
                    start_s=word.start_s,
                    end_s=word.end_s,
                    success=word.success,
                    p_align=word.p_align,
                )
                for word in wire.words
            ),
        )

    async def request_download(
        self, token: str, song_id: str, *, fmt: DownloadFormat, confirm: bool
    ) -> SunoDownload:
        body: dict[str, object] = {"format": fmt}
        if confirm:
            body["confirm"] = True
        wire = await self._call(
            token, _Operation.DOWNLOAD, WireDownload, song_id=song_id, json=body
        )
        if wire.status == "ok" and (not wire.url or wire.expires_at is None or wire.format is None):
            self._refuse_shape(_Operation.DOWNLOAD, "$.url")
        return SunoDownload(
            status=wire.status,
            url=wire.url if wire.status == "ok" else None,
            expires_at=wire.expires_at,
            format=wire.format,
        )

    # -- internals --------------------------------------------------------------------------

    def _song(self, wire: WireSong, operation: _Operation) -> SunoSong:
        if wire.status == "complete" and wire.metadata.duration is None:
            self._refuse_shape(operation, "$.metadata.duration")
        image = wire.cover_image_url
        return SunoSong(
            id=wire.id,
            title=wire.title,
            status=wire.status,
            duration_s=wire.metadata.duration,
            created_at=wire.created_at,
            image_url=image if image is not None and image.startswith("https://") else None,
            lyrics=wire.metadata.lyrics,
            style=wire.metadata.style,
            negative_style=wire.metadata.negative_style,
        )

    async def _call[T](
        self,
        token: str,
        operation: _Operation,
        answer_type: type[T],
        *,
        song_id: str | None = None,
        params: Mapping[str, str | int] | None = None,
        json: Mapping[str, object] | None = None,
    ) -> T:
        template = _TEMPLATES[operation]
        # The id is percent-encoded whole: it can never add a path segment or a query.
        path = template if song_id is None else template.replace("{id}", quote(song_id, safe=""))
        method = "GET" if json is None else "POST"
        started = time.monotonic()
        try:
            response = await self._http.request(
                method,
                f"{self._base_url}{path}",
                params=None if params is None else dict(params),
                json=None if json is None else dict(json),
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            # ``from None``: the cause can quote the URL (a song id) or the header (the token).
            error = SunoUnavailable()
            self._log(method, template, None, started, error)
            raise error from None

        if not response.is_success:
            refusal = self._refusal(response, operation)
            self._log(method, template, response.status_code, started, refusal)
            raise refusal
        try:
            answer = msgspec.json.decode(response.content, type=answer_type, strict=True)
        except msgspec.DecodeError as exc:
            # Only where it went wrong: msgspec's message can quote the offending value.
            found = _ERROR_PATH.search(str(exc))
            self._refuse_shape(operation, found.group(1) if found else "$")
        self._log(method, template, response.status_code, started, None)
        return answer

    @staticmethod
    def _refusal(response: httpx.Response, operation: _Operation) -> SunoError:
        """The error for a non-2xx answer, from its status and its machine fields only."""
        status = response.status_code
        try:
            body = msgspec.json.decode(response.content, type=WireErrorBody, strict=True)
        except msgspec.DecodeError:
            body = WireErrorBody()
        markers = {value for value in (body.code, body.reason) if value}

        if status == 401:
            return SunoUnauthorized()
        if status == 429 or markers & _RATE_LIMIT_MARKERS:
            return SunoRateLimited(retry_after=_retry_after(response.headers.get("retry-after")))
        if status >= 500:
            return SunoUnavailable()
        if status == 402 or markers & _CREDIT_MARKERS:
            return SunoInsufficientCredits()
        if status == 403:
            # Not observed yet: a refused library read is how an account without access shows.
            if operation is _Operation.LIBRARY:
                return SunoAccessNotEnabled()
            if operation is _Operation.DOWNLOAD and markers & _DOWNLOAD_REFUSED_MARKERS:
                return SunoDownloadNotAllowed()
            return SunoUnavailable()
        # A 404 on the library is a changed path, not a missing song.
        if operation is not _Operation.LIBRARY and (status == 404 or markers & _NOT_FOUND_MARKERS):
            return SunoSongNotFound()
        return SunoUnavailable()

    @staticmethod
    def _refuse_shape(operation: _Operation, error_path: str) -> NoReturn:
        logger.warning("suno.unexpected_answer", path=_TEMPLATES[operation], error_path=error_path)
        raise SunoUnavailable from None

    @staticmethod
    def _log(
        method: str,
        template: str,
        status: int | None,
        started: float,
        error: SunoError | None,
    ) -> None:
        log = logger.info if error is None else logger.warning
        log(
            "suno.call",
            method=method,
            path=template,
            status=status,
            duration_ms=round((time.monotonic() - started) * 1000),
            error=None if error is None else error.code,
        )


def _retry_after(header: str | None) -> int:
    """Suno's ``Retry-After`` in seconds (a number or an HTTP date), else a default."""
    if header is None:
        return DEFAULT_RATE_LIMIT_RETRY_AFTER_S
    value = header.strip()
    if value.isascii() and value.isdigit():
        seconds = int(value)
    else:
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return DEFAULT_RATE_LIMIT_RETRY_AFTER_S
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        seconds = int((moment - datetime.now(UTC)).total_seconds())
    return min(max(seconds, 1), _MAX_RETRY_AFTER_S)
