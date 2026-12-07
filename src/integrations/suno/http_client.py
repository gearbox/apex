"""The REST adapter: :class:`~src.integrations.suno.port.SunoClientPort` over ``/v0``.

Errors are decided by the HTTP status and Suno's ``code`` / ``reason`` fields, never by message
text (SL-8). Nothing is retried here: the one retry after a 401 belongs to the account service,
the download ``POST`` is never retried, and the retries of a creation belong to the generation
worker, which sends the same body under the same idempotency key.

The audio stream is the one answer whose body is not buffered: the token goes to Suno's API only,
and a redirect is followed without it (``stream.py``) or not at all.

Logs carry the event ``suno.call``, the path **template**, the status, the duration, our error
code and validated provider machine identifiers (code, reason, request id). Never a song id, title,
URL, token or message.
"""

from __future__ import annotations

import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Final, NoReturn
from urllib.parse import quote

import httpx
import msgspec
import structlog

from src.core.suno import SUNO_MODEL_PATTERN, SUNO_VARIETY_MAX
from src.integrations.suno.download import REDIRECT_STATUSES
from src.integrations.suno.errors import (
    DEFAULT_RATE_LIMIT_RETRY_AFTER_S,
    SunoAccessNotEnabled,
    SunoDownloadNotAllowed,
    SunoError,
    SunoFeatureNotOnPlan,
    SunoIdempotencyConflict,
    SunoInsufficientCredits,
    SunoInsufficientScope,
    SunoRateLimited,
    SunoRequestRefused,
    SunoSongNotFound,
    SunoUnauthorized,
    SunoUnavailable,
    SunoVoiceNotFound,
)
from src.integrations.suno.port import (
    SongPage,
    SunoAccount,
    SunoAlignment,
    SunoAnalysis,
    SunoBeat,
    SunoCreation,
    SunoDownload,
    SunoSection,
    SunoSong,
    SunoSongOptions,
    SunoStream,
    SunoVoice,
    SunoWord,
    VoicePage,
)
from src.integrations.suno.wire import (
    WireAccountUsage,
    WireAlignment,
    WireAnalysis,
    WireCreation,
    WireDownload,
    WireErrorBody,
    WireLibraryPage,
    WireSong,
    WireVoicePage,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    from src.integrations.suno.port import (
        DownloadFormat,
        SunoCreateBody,
        VoiceCollection,
    )
    from src.integrations.suno.stream import SunoStreamFetcher

__all__ = ["HttpSunoClient"]

logger = structlog.get_logger(__name__)
_SUNO_MODEL = re.compile(SUNO_MODEL_PATTERN)

_RATE_LIMIT_MARKERS: Final = frozenset({"rate_limited", "quota_exceeded", "daily_limit_exceeded"})
_CREDIT_MARKERS: Final = frozenset({"insufficient_credits", "quota_exhausted"})
_SCOPE_MARKERS: Final = frozenset({"insufficient_scope"})
_NOT_FOUND_MARKERS: Final = frozenset({"not_found", "invalid_asset"})
_DOWNLOAD_REFUSED_MARKERS: Final = frozenset(
    {"plan_required", "no_permission", "feature_not_on_plan", "forbidden"}
)
_PLAN_MARKERS: Final = frozenset({"plan_required", "feature_not_on_plan"})
_MAX_RETRY_AFTER_S: Final = 86_400
_ERROR_PATH: Final = re.compile(r" - at `(\$[^`]*)`$")
_CLIP_ID: Final = re.compile(r"\A[A-Za-z0-9-]{1,64}\Z")
"""A song id Apex can store and import."""
_SUNO_CODE: Final = re.compile(r"\A[a-z][a-z0-9_]{0,39}\Z")
"""Suno's own machine code is passed on only when it looks like one."""
_REQUEST_ID: Final = re.compile(r"\A[0-9a-fA-F-]{8,64}\Z")
_AUDIO_TYPE: Final = re.compile(r"\Aaudio/[a-z0-9.+-]{1,60}\Z")
_CONTENT_RANGE: Final = re.compile(r"\Abytes \d{1,18}-\d{1,18}/(\d{1,18}|\*)\Z")
_STREAMABLE_STATUSES: Final = frozenset({200, 206})


class _Operation(StrEnum):
    """Which call was made: the same status means different things on different paths."""

    LIBRARY = "library"
    SONG = "song"
    ALIGNMENT = "alignment"
    ANALYSIS = "analysis"
    DOWNLOAD = "download"
    CREATE = "create"
    ACCOUNT = "account"
    VOICES = "voices"
    STREAM = "stream"


_TEMPLATES: Final[Mapping[_Operation, str]] = {
    _Operation.LIBRARY: "/library",
    _Operation.SONG: "/audio/{id}",
    _Operation.ALIGNMENT: "/audio/{id}/lyrics-alignment",
    _Operation.ANALYSIS: "/audio/{id}/analysis",
    _Operation.DOWNLOAD: "/audio/{id}/download",
    _Operation.CREATE: "/audio",
    _Operation.ACCOUNT: "/account/usage",
    _Operation.VOICES: "/voices",
    _Operation.STREAM: "/audio/{id}/stream",
}
# Reads of the account itself: a 403 means Suno has not enabled it for connected apps, and a 404
# means the path changed, never that a song is missing.
_ACCOUNT_READS: Final = frozenset({_Operation.LIBRARY, _Operation.ACCOUNT, _Operation.VOICES})


@dataclass(frozen=True, slots=True)
class _Refusal:
    error: SunoError
    suno_code: str | None
    suno_reason: str | None


class HttpSunoClient:
    """Suno's REST API ``/v0`` over one shared ``httpx`` client (the process owns and closes it)."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        base_url: str,
        stream_http: httpx.AsyncClient | None = None,
        stream_redirects: SunoStreamFetcher | None = None,
    ) -> None:
        """Args:
        http: From :func:`~src.integrations.suno.transport.build_suno_http_client`.
        base_url: ``SUNO_API_BASE_URL``, e.g. ``https://api.suno.com/v0``.
        stream_http: A client for the audio streams, so that long-lived listeners never
            exhaust the connections of the API calls; ``http`` when omitted.
        stream_redirects: Follows a stream redirect without credentials; ``None`` (no
            ``SUNO_STREAM_HOST_SUFFIXES``) refuses one.
        """
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._stream_http = stream_http or http
        self._stream_redirects = stream_redirects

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

    async def get_analysis(self, token: str, song_id: str) -> SunoAnalysis:
        wire = await self._call(token, _Operation.ANALYSIS, WireAnalysis, song_id=song_id)
        return SunoAnalysis(
            status=wire.status,
            bpm=wire.bpm,
            time_signature=wire.time_signature,
            key=wire.key,
            duration_s=wire.duration_s,
            beats=tuple(SunoBeat(beat.time_s, beat.bar_position) for beat in wire.beats or ()),
            sections=tuple(
                SunoSection(section.start_s, section.end_s, section.label)
                for section in wire.sections or ()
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
            credits_remaining=(
                wire.credits_remaining if wire.status == "requires_credit" else None
            ),
        )

    async def create_song(
        self, token: str, body: SunoCreateBody, *, idempotency_key: str
    ) -> SunoCreation:
        wire, headers = await self._call_with_headers(
            token,
            _Operation.CREATE,
            WireCreation,
            json=_creation_json(body),
            extra_headers={"Idempotency-Key": idempotency_key},
            sent_voice=body.voice_id is not None,
        )
        clip_ids = [wire.id] if wire.clip_ids is None else wire.clip_ids
        if (
            not clip_ids
            or len(set(clip_ids)) != len(clip_ids)
            or not all(_CLIP_ID.match(clip_id) for clip_id in clip_ids)
        ):
            self._refuse_shape(_Operation.CREATE, "$.clip_ids")
        return SunoCreation(
            id=wire.id,
            clip_ids=tuple(clip_ids),
            status=wire.status,
            replayed=headers.get("idempotency-replayed", "").strip().lower() == "true",
        )

    async def get_account(self, token: str) -> SunoAccount:
        wire = await self._call(token, _Operation.ACCOUNT, WireAccountUsage)
        account = wire.suno_account
        return SunoAccount(
            plan_name=account.plan.name,
            credits_remaining=account.credits_remaining,
            download_credits_remaining=account.download_credits_remaining,
            monthly_limit=account.monthly_limit,
            allowed_models=tuple(wire.allowed_models),
            features=frozenset(wire.features),
        )

    async def list_voices(
        self,
        token: str,
        *,
        collection: VoiceCollection,
        cursor: str | None,
        limit: int,
        query: str | None,
    ) -> VoicePage:
        params: dict[str, str | int] = {"collection": collection, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        if query is not None:
            params["query"] = query
        page = await self._call(token, _Operation.VOICES, WireVoicePage, params=params)
        return VoicePage(
            items=tuple(
                SunoVoice(
                    id=voice.id,
                    name=voice.name,
                    image_url=_https_only(voice.image_url),
                    is_owned=voice.is_owned,
                )
                for voice in page.voices
            ),
            next_cursor=page.next_cursor or None,
        )

    @asynccontextmanager
    async def open_stream(
        self, token: str, song_id: str, *, range_header: str | None
    ) -> AsyncIterator[SunoStream]:
        response = await self._open_stream_response(token, song_id, range_header)
        try:
            yield _stream_of(response)
        finally:
            await response.aclose()

    # -- internals --------------------------------------------------------------------------

    def _song(self, wire: WireSong, operation: _Operation) -> SunoSong:
        if wire.status == "complete" and wire.metadata.duration is None:
            self._refuse_shape(operation, "$.metadata.duration")
        model, model_dropped = self._song_model(wire.metadata.model)
        (weirdness, style_influence, variety), dropped_controls = self._song_controls(
            wire.metadata.controls
        )
        max_mode, max_mode_dropped = self._song_max_mode(wire.metadata.max_mode)
        if model_dropped:
            logger.warning("suno.song.option_dropped", field="model")
        for field in dropped_controls:
            logger.warning("suno.song.option_dropped", field=field)
        if max_mode_dropped:
            logger.warning("suno.song.option_dropped", field="max_mode")
        return SunoSong(
            id=wire.id,
            title=wire.title,
            status=wire.status,
            duration_s=wire.metadata.duration,
            created_at=wire.created_at,
            image_url=_https_only(wire.cover_image_url),
            lyrics=wire.metadata.lyrics,
            style=wire.metadata.style,
            negative_style=wire.metadata.negative_style,
            options=SunoSongOptions(
                model=model,
                weirdness=weirdness,
                style_influence=style_influence,
                variety=variety,
                max_mode=max_mode,
            ),
            song_url=_https_only(wire.song_url),
        )

    @staticmethod
    def _song_model(value: object) -> tuple[str | None, bool]:
        if value is None:
            return None, False
        if not isinstance(value, str) or _SUNO_MODEL.fullmatch(value) is None:
            return None, True
        return value, False

    @staticmethod
    def _song_controls(
        value: object,
    ) -> tuple[tuple[float | None, float | None, int | None], tuple[str, ...]]:
        if value is None:
            return (None, None, None), ()
        if not isinstance(value, dict):
            return (None, None, None), ("controls",)
        dropped: list[str] = []
        if "weirdness" in value:
            weirdness, invalid = HttpSunoClient._song_control(value["weirdness"])
            if invalid:
                dropped.append("weirdness")
        else:
            weirdness = None
        if "style_influence" in value:
            style_influence, invalid = HttpSunoClient._song_control(value["style_influence"])
            if invalid:
                dropped.append("style_influence")
        else:
            style_influence = None
        if "variety" in value:
            variety, invalid = HttpSunoClient._song_variety(value["variety"])
            if invalid:
                dropped.append("variety")
        else:
            variety = None
        return (weirdness, style_influence, variety), tuple(dropped)

    @staticmethod
    def _song_control(value: object) -> tuple[float | None, bool]:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
            return None, True
        return float(value), False

    @staticmethod
    def _song_variety(value: object) -> tuple[int | None, bool]:
        if type(value) is not int or not 0 <= value <= SUNO_VARIETY_MAX:
            return None, True
        return value, False

    @staticmethod
    def _song_max_mode(value: object) -> tuple[bool, bool]:
        if value is True:
            return True, False
        if value is False or value is None:
            return False, False
        return False, True

    async def _open_stream_response(
        self, token: str, song_id: str, range_header: str | None
    ) -> httpx.Response:
        """The open ``200`` / ``206`` audio answer of a stream; the caller closes it."""
        template = _TEMPLATES[_Operation.STREAM]
        path = template.replace("{id}", quote(song_id, safe=""))
        # Identity: the length and the byte range must describe the bytes that are passed on.
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "audio/*",
            "Accept-Encoding": "identity",
        }
        if range_header is not None:
            headers["Range"] = range_header
        started = time.monotonic()
        try:
            response = await self._stream_http.send(
                self._stream_http.build_request("GET", f"{self._base_url}{path}", headers=headers),
                stream=True,
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            error = SunoUnavailable()
            self._log("GET", template, None, started, error)
            raise error from None
        try:
            if response.status_code in REDIRECT_STATUSES:
                response = await self._follow_redirect(response, range_header, started)
            elif response.status_code not in _STREAMABLE_STATUSES:
                await self._refuse_stream(response, started)
            self._check_audio(response, started)
        except BaseException:
            await response.aclose()
            raise
        self._log("GET", template, response.status_code, started, None)
        return response

    async def _follow_redirect(
        self, response: httpx.Response, range_header: str | None, started: float
    ) -> httpx.Response:
        """The audio behind a redirect, fetched **without the token**, or a refusal."""
        template = _TEMPLATES[_Operation.STREAM]
        location = response.headers.get("location")
        status = response.status_code
        origin = response.request.url
        await response.aclose()
        if self._stream_redirects is None or not location:
            error = SunoUnavailable()
            self._log("GET", template, status, started, error)
            raise error
        followed = await self._stream_redirects.follow(origin, location, range_header=range_header)
        if followed.status_code not in _STREAMABLE_STATUSES:
            # Never mapped like Suno's own answers: a media host's 401 says nothing of our token.
            error = SunoUnavailable()
            self._log("GET", template, followed.status_code, started, error)
            await followed.aclose()
            raise error
        return followed

    async def _refuse_stream(self, response: httpx.Response, started: float) -> NoReturn:
        try:
            await response.aread()
        except (httpx.HTTPError, httpx.StreamError):
            refusal = _Refusal(SunoUnavailable(), None, None)
        else:
            refusal = self._refusal(response, _Operation.STREAM)
        self._log(
            "GET",
            _TEMPLATES[_Operation.STREAM],
            response.status_code,
            started,
            refusal.error,
            suno_code=refusal.suno_code,
            suno_reason=refusal.suno_reason,
            suno_request_id=_request_id(response),
        )
        raise refusal.error

    def _check_audio(self, response: httpx.Response, started: float) -> None:
        """Only audio, unencoded, is passed on."""
        template = _TEMPLATES[_Operation.STREAM]
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if _media_type(response) is None or encoding != "identity":
            error = SunoUnavailable()
            self._log("GET", template, response.status_code, started, error)
            raise error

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
        answer, _ = await self._call_with_headers(
            token, operation, answer_type, song_id=song_id, params=params, json=json
        )
        return answer

    async def _call_with_headers[T](
        self,
        token: str,
        operation: _Operation,
        answer_type: type[T],
        *,
        song_id: str | None = None,
        params: Mapping[str, str | int] | None = None,
        json: Mapping[str, object] | None = None,
        extra_headers: Mapping[str, str] | None = None,
        sent_voice: bool = False,
    ) -> tuple[T, httpx.Headers]:
        template = _TEMPLATES[operation]
        # The id is percent-encoded whole: it can never add a path segment or a query.
        path = template if song_id is None else template.replace("{id}", quote(song_id, safe=""))
        method = "GET" if json is None else "POST"
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        headers.update(extra_headers or {})
        started = time.monotonic()
        try:
            response = await self._http.request(
                method,
                f"{self._base_url}{path}",
                params=None if params is None else dict(params),
                json=None if json is None else dict(json),
                headers=headers,
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            # ``from None``: the cause can quote the URL (a song id) or the header (the token).
            error = SunoUnavailable()
            self._log(method, template, None, started, error)
            raise error from None

        if not response.is_success:
            refusal = self._refusal(response, operation, sent_voice=sent_voice)
            self._log(
                method,
                template,
                response.status_code,
                started,
                refusal.error,
                suno_code=refusal.suno_code,
                suno_reason=refusal.suno_reason,
                suno_request_id=_request_id(response),
            )
            raise refusal.error
        try:
            answer = msgspec.json.decode(response.content, type=answer_type, strict=True)
        except msgspec.DecodeError as exc:
            # Only where it went wrong: msgspec's message can quote the offending value.
            found = _ERROR_PATH.search(str(exc))
            self._refuse_shape(operation, found.group(1) if found else "$")
        self._log(method, template, response.status_code, started, None)
        return answer, response.headers

    @staticmethod
    def _refusal(
        response: httpx.Response, operation: _Operation, *, sent_voice: bool = False
    ) -> _Refusal:
        """The error for a non-2xx answer, from its status and its machine fields only."""
        try:
            body = msgspec.json.decode(response.content, type=WireErrorBody, strict=True)
        except msgspec.DecodeError:
            body = WireErrorBody()
        code = body.code if body.code and _SUNO_CODE.fullmatch(body.code) else None
        reason = body.reason if body.reason and _SUNO_CODE.fullmatch(body.reason) else None
        return _Refusal(
            HttpSunoClient._classify(response, operation, body, sent_voice=sent_voice), code, reason
        )

    @staticmethod
    def _classify(
        response: httpx.Response, operation: _Operation, body: WireErrorBody, *, sent_voice: bool
    ) -> SunoError:
        status = response.status_code
        markers = {value for value in (body.code, body.reason) if value}

        if status == 401:
            return SunoUnauthorized()
        if status == 403 and markers & _SCOPE_MARKERS:
            return SunoInsufficientScope()
        if status == 429 or markers & _RATE_LIMIT_MARKERS:
            return SunoRateLimited(retry_after=_retry_after(response.headers.get("retry-after")))
        if status >= 500:
            return SunoUnavailable()
        if status == 402 or markers & _CREDIT_MARKERS:
            return SunoInsufficientCredits()
        if operation is _Operation.CREATE:
            return _creation_refusal(status, body, markers, sent_voice=sent_voice)
        if status == 403:
            # Not observed yet: a refused account read is how an account without access shows.
            if operation in _ACCOUNT_READS:
                return SunoAccessNotEnabled()
            if operation is _Operation.DOWNLOAD and markers & _DOWNLOAD_REFUSED_MARKERS:
                return SunoDownloadNotAllowed()
            return SunoUnavailable()
        # A 404 on an account read is a changed path, not a missing song.
        if operation not in _ACCOUNT_READS and (status == 404 or markers & _NOT_FOUND_MARKERS):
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
        *,
        suno_code: str | None = None,
        suno_reason: str | None = None,
        suno_request_id: str | None = None,
    ) -> None:
        log = logger.info if error is None else logger.warning
        machine_fields = (
            {}
            if error is None
            else {
                "suno_code": suno_code,
                "suno_reason": suno_reason,
                "suno_request_id": suno_request_id,
            }
        )
        log(
            "suno.call",
            method=method,
            path=template,
            status=status,
            duration_ms=round((time.monotonic() - started) * 1000),
            error=None if error is None else error.code,
            **machine_fields,
        )


def _request_id(response: httpx.Response) -> str | None:
    value = response.headers.get("x-request-id")
    return value if value and _REQUEST_ID.fullmatch(value) else None


def _creation_refusal(
    status: int, body: WireErrorBody, markers: set[str], *, sent_voice: bool
) -> SunoError:
    """A refused creation (after the shared 401 / 429 / 5xx / credit rules).

    Only what a status or a recorded machine code decides is named. A ``400`` for an unknown model
    or a voice that is not ready cannot be told from the tool definitions alone, so until a fixture
    shows its code it is ``suno_request_refused``: honest, never a guess.
    """
    if status == 409:
        return SunoIdempotencyConflict()
    if status == 403 and markers & _PLAN_MARKERS:
        return SunoFeatureNotOnPlan()
    if status == 404:
        # "An unknown voice is 404". Without a voice in the request, the path itself is wrong.
        return SunoVoiceNotFound() if sent_voice else SunoUnavailable()
    if status in (400, 403, 422):
        code = body.code
        return SunoRequestRefused(code if code and _SUNO_CODE.match(code) else None)
    return SunoUnavailable()


def _creation_json(body: SunoCreateBody) -> dict[str, object]:
    """The request body in a fixed order, so a retry sends byte-identical input; every ``None``
    is left out."""
    controls: dict[str, object] = {}
    if body.controls is not None:
        controls = {
            name: value
            for name, value in (
                ("style_influence", body.controls.style_influence),
                ("weirdness", body.controls.weirdness),
                ("variety", body.controls.variety),
            )
            if value is not None
        }
    fields: tuple[tuple[str, object], ...] = (
        ("title", body.title),
        ("style", body.style),
        ("negative_style", body.negative_style),
        ("lyrics", body.lyrics),
        ("instrumental", body.instrumental),
        ("model", body.model),
        ("vocal_gender", body.vocal_gender),
        ("voice_id", body.voice_id),
        ("controls", controls or None),
    )
    return {name: value for name, value in fields if value is not None}


def _https_only(url: str | None) -> str | None:
    """``url`` if the app may show or open it (a browser follows these)."""
    return url if url is not None and url.startswith("https://") else None


def _media_type(response: httpx.Response) -> str | None:
    """The answer's ``audio/*`` media type, without parameters; ``None`` for anything else."""
    value = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return value if _AUDIO_TYPE.match(value) else None


def _stream_of(response: httpx.Response) -> SunoStream:
    """The open answer as the port's value. Only the headers that describe the bytes are taken."""
    media_type = _media_type(response) or "application/octet-stream"  # checked on opening
    length = response.headers.get("content-length", "")
    content_range = response.headers.get("content-range", "")
    accept_ranges = response.headers.get("accept-ranges", "").strip().lower()
    return SunoStream(
        status_code=response.status_code,
        content_type=media_type,
        content_length=int(length) if length.isascii() and length.isdigit() else None,
        content_range=(
            content_range
            if response.status_code == 206 and _CONTENT_RANGE.match(content_range)
            else None
        ),
        accept_ranges=accept_ranges if accept_ranges in ("bytes", "none") else None,
        body=_chunks(response),
    )


async def _chunks(response: httpx.Response) -> AsyncIterator[bytes]:
    """The body as it arrives (only identity encoding is admitted, so these are the bytes on the
    wire). The client's read timeout bounds the wait for each chunk; there is no byte cap, because
    nothing is buffered."""
    try:
        async for chunk in response.aiter_bytes():
            yield chunk
    except (httpx.HTTPError, httpx.StreamError) as exc:
        # ``from None``: an httpx error can quote the URL.
        logger.warning("suno.stream_interrupted", error=type(exc).__name__)
        raise SunoUnavailable from None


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
