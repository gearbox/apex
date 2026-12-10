"""The REST adapter: :class:`~src.integrations.suno.port.SunoClientPort` over ``/v0``.

Errors are decided by the HTTP status and Suno's ``code`` / ``reason`` fields, never by message
text (SL-8). Nothing is retried here: the one retry after a 401 belongs to the account service,
the download ``POST`` is never retried, and the retries of a creation belong to the generation
worker, which sends the same body under the same idempotency key.

Logs carry the event ``suno.call``, the path **template**, the status, the duration, our error
code and validated provider machine identifiers (code, reason, request id). Never a song id, title,
URL, token or message.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, NoReturn
from urllib.parse import quote

import httpx
import msgspec
import structlog

from src.core.suno import SUNO_MODEL_PATTERN, SUNO_VARIETY_MAX
from src.integrations.suno.call_log import log_call
from src.integrations.suno.errors import (
    SunoError,
    SunoUnavailable,
)
from src.integrations.suno.port import (
    SongPage,
    SunoAccount,
    SunoAlignment,
    SunoAnalysis,
    SunoBeat,
    SunoDownload,
    SunoSection,
    SunoSong,
    SunoSongOptions,
    SunoVoice,
    SunoWord,
    VoicePage,
)
from src.integrations.suno.refusals import SunoOperation, classify
from src.integrations.suno.wire import (
    WireAccountUsage,
    WireAlignment,
    WireAnalysis,
    WireDownload,
    WireErrorBody,
    WireLibraryPage,
    WireSong,
    WireVoicePage,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.integrations.suno.port import (
        DownloadFormat,
        VoiceCollection,
    )

__all__ = ["HttpSunoClient"]

logger = structlog.get_logger(__name__)
_SUNO_MODEL = re.compile(SUNO_MODEL_PATTERN)

_ERROR_PATH: Final = re.compile(r" - at `(\$[^`]*)`$")
_MACHINE_FIELD: Final = re.compile(r"\A[a-z][a-z0-9_]{0,39}\Z")
_REQUEST_ID: Final = re.compile(r"\A[0-9a-fA-F-]{8,64}\Z")
_TEMPLATES: Final[Mapping[SunoOperation, str]] = {
    SunoOperation.LIBRARY: "/library",
    SunoOperation.SONG: "/audio/{id}",
    SunoOperation.ALIGNMENT: "/audio/{id}/lyrics-alignment",
    SunoOperation.ANALYSIS: "/audio/{id}/analysis",
    SunoOperation.DOWNLOAD: "/audio/{id}/download",
    SunoOperation.ACCOUNT: "/account/usage",
    SunoOperation.VOICES: "/voices",
}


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
    ) -> None:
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
        page = await self._call(token, SunoOperation.LIBRARY, WireLibraryPage, params=params)
        return SongPage(
            items=tuple(self._song(item, SunoOperation.LIBRARY) for item in page.items),
            next_cursor=page.next_cursor or None,
        )

    async def get_song(self, token: str, song_id: str) -> SunoSong:
        wire = await self._call(token, SunoOperation.SONG, WireSong, song_id=song_id)
        return self._song(wire, SunoOperation.SONG)

    async def get_lyrics_alignment(self, token: str, song_id: str) -> SunoAlignment:
        wire = await self._call(token, SunoOperation.ALIGNMENT, WireAlignment, song_id=song_id)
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
        wire = await self._call(token, SunoOperation.ANALYSIS, WireAnalysis, song_id=song_id)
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
            token, SunoOperation.DOWNLOAD, WireDownload, song_id=song_id, json=body
        )
        if wire.status == "ok" and (not wire.url or wire.expires_at is None or wire.format is None):
            self._refuse_shape(SunoOperation.DOWNLOAD, "$.url")
        return SunoDownload(
            status=wire.status,
            url=wire.url if wire.status == "ok" else None,
            expires_at=wire.expires_at,
            format=wire.format,
            credits_remaining=(
                wire.credits_remaining if wire.status == "requires_credit" else None
            ),
        )

    async def get_account(self, token: str) -> SunoAccount:
        wire = await self._call(token, SunoOperation.ACCOUNT, WireAccountUsage)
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
        page = await self._call(token, SunoOperation.VOICES, WireVoicePage, params=params)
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

    # -- internals --------------------------------------------------------------------------

    def _song(self, wire: WireSong, operation: SunoOperation) -> SunoSong:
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
        return (False, False) if value is False or value is None else (False, True)

    async def _call[T](
        self,
        token: str,
        operation: SunoOperation,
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
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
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
            refusal = self._refusal(response, operation)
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
        return answer

    @staticmethod
    def _refusal(response: httpx.Response, operation: SunoOperation) -> _Refusal:
        """The error for a non-2xx answer, from its status and its machine fields only."""
        try:
            body = msgspec.json.decode(response.content, type=WireErrorBody, strict=True)
        except msgspec.DecodeError:
            body = WireErrorBody()
        code = body.code if body.code and _MACHINE_FIELD.fullmatch(body.code) else None
        reason = body.reason if body.reason and _MACHINE_FIELD.fullmatch(body.reason) else None
        return _Refusal(
            classify(
                response.status_code,
                code=code,
                reason=reason,
                retry_after=response.headers.get("retry-after"),
                operation=operation,
            ),
            code,
            reason,
        )

    @staticmethod
    def _refuse_shape(operation: SunoOperation, error_path: str) -> NoReturn:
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
        log_call(
            method,
            template,
            status,
            started,
            error,
            suno_code=suno_code,
            suno_reason=suno_reason,
            suno_request_id=suno_request_id,
        )


def _request_id(response: httpx.Response) -> str | None:
    value = response.headers.get("x-request-id")
    return value if value and _REQUEST_ID.fullmatch(value) else None


def _https_only(url: str | None) -> str | None:
    """``url`` if the app may show or open it (a browser follows these)."""
    return url if url is not None and url.startswith("https://") else None
