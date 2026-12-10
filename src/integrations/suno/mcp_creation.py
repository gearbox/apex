"""Suno song creation through its MCP ``audio-create`` tool."""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Final, NoReturn

import msgspec
import structlog

from src.integrations.mcp.content import first_text_block
from src.integrations.mcp.errors import McpError, McpHttpError, McpProtocolError
from src.integrations.suno.call_log import log_call
from src.integrations.suno.creation_body import creation_arguments
from src.integrations.suno.errors import (
    SunoError,
    SunoInsufficientScope,
    SunoRequestRefused,
    SunoUnauthorized,
    SunoUnavailable,
)
from src.integrations.suno.port import SunoCreation, SunoCreationPort
from src.integrations.suno.refusals import SunoOperation, classify
from src.integrations.suno.wire import WireCreation, WireErrorBody

if TYPE_CHECKING:
    from src.integrations.mcp.client import McpToolCaller
    from src.integrations.mcp.wire import ToolResult
    from src.integrations.suno.port import SunoCreateBody

__all__ = ["McpSunoCreator", "creation_arguments"]

logger = structlog.get_logger(__name__)
_CLIP_ID: Final = re.compile(r"\A[A-Za-z0-9-]{1,64}\Z")
_ERROR_PATH: Final = re.compile(r" - at `(\$[^`]*)`$")
_MACHINE_FIELD: Final = re.compile(r"\A[a-z][a-z0-9_]{0,39}\Z")
_LEADING_JSON: Final = json.JSONDecoder()


class McpSunoCreator(SunoCreationPort):
    """``SunoCreationPort`` over Suno's MCP endpoint. Only ``audio-create`` is used."""

    def __init__(self, mcp: McpToolCaller, *, url: str, max_clips: int) -> None:
        if max_clips < 1:
            raise ValueError("max_clips must be at least one")
        self._mcp = mcp
        self._url = url
        self._max_clips = max_clips

    async def create_song(
        self,
        token: str,
        body: SunoCreateBody,
        *,
        idempotency_key: str,
    ) -> SunoCreation:
        started = time.monotonic()
        arguments = creation_arguments(body)
        arguments["idempotency_key"] = idempotency_key
        try:
            call = await self._mcp.call_tool(
                self._url,
                bearer=token,
                name="audio-create",
                arguments=arguments,
            )
        except McpHttpError as exc:
            refusal, code, reason = self._http_refusal(exc, sent_voice=body.voice_id is not None)
            log_call(
                "POST",
                "mcp:audio-create",
                exc.status,
                started,
                refusal,
                suno_code=code,
                suno_reason=reason,
            )
            raise refusal from None
        except McpError:
            error = SunoUnavailable()
            log_call("POST", "mcp:audio-create", None, started, error)
            raise error from None

        result = call.result
        if result.isError:
            # recorded: text-only tool errors; never inspect their content text
            refusal = self._tool_refusal(result.structuredContent, body.voice_id is not None)
            log_call("POST", "mcp:audio-create", None, started, refusal)
            raise refusal

        try:
            value = _creation_payload(result, started)
        except McpProtocolError:
            _unexpected_shape("$.content", started=started)

        if isinstance(value, dict) and "clip_ids" not in value:
            _unexpected_shape("$.clip_ids", started=started)

        try:
            wire = msgspec.convert(value, WireCreation, strict=True)
        except (msgspec.DecodeError, TypeError, ValueError) as exc:
            match = _ERROR_PATH.search(str(exc))
            _unexpected_shape(match.group(1) if match else "$", started=started)

        clip_ids = wire.clip_ids
        if not 1 <= len(clip_ids) <= self._max_clips:
            _unexpected_shape("$.clip_ids", started=started, clip_count=len(clip_ids))
        if len(set(clip_ids)) != len(clip_ids):
            _unexpected_shape("$.clip_ids", started=started)
        for index, clip_id in enumerate(clip_ids):
            if _CLIP_ID.fullmatch(clip_id) is None:
                _unexpected_shape(f"$.clip_ids[{index}]", started=started)

        log_call("POST", "mcp:audio-create", None, started, None)
        return SunoCreation(
            id=wire.id,
            clip_ids=tuple(clip_ids),
            status=wire.status,
            replayed=None,
        )

    @staticmethod
    def _http_refusal(
        error: McpHttpError, *, sent_voice: bool
    ) -> tuple[SunoError, str | None, str | None]:
        if error.status == 401:
            return SunoUnauthorized(), None, None
        if (
            error.status == 403
            and error.www_authenticate is not None
            and "insufficient_scope" in error.www_authenticate
        ):
            return SunoInsufficientScope(), None, None
        body = _wire_error(error.body)
        code = body.code if body.code and _MACHINE_FIELD.fullmatch(body.code) else None
        reason = body.reason if body.reason and _MACHINE_FIELD.fullmatch(body.reason) else None
        refusal = classify(
            error.status,
            code=code,
            reason=reason,
            retry_after=error.retry_after,
            operation=SunoOperation.CREATE,
            sent_voice=sent_voice,
        )
        return refusal, code, reason

    @staticmethod
    def _tool_refusal(structured: dict[str, object] | None, sent_voice: bool) -> SunoError:
        if structured is None:
            return SunoRequestRefused(None)
        status_value = structured.get("status")
        status = status_value if type(status_value) is int else 0
        code_value = structured.get("code")
        reason_value = structured.get("reason")
        code = code_value if isinstance(code_value, str) else None
        reason = reason_value if isinstance(reason_value, str) else None
        if status == 0 and code is None and reason is None:
            return SunoRequestRefused(None)
        return classify(
            status,
            code=code,
            reason=reason,
            retry_after=None,
            operation=SunoOperation.CREATE,
            sent_voice=sent_voice,
        )


def _creation_payload(result: ToolResult, started: float) -> object:
    """Read ``structuredContent`` or the leading JSON of the first text block (E11, D5 prime)."""
    if result.structuredContent is not None:
        return result.structuredContent
    text = first_text_block(result)
    if text is None:
        _unexpected_shape("$.content", started=started)
    text = text.lstrip()
    if not text.startswith("{"):
        _unexpected_shape("$.content[0].text", started=started)
    try:
        value, _ = _LEADING_JSON.raw_decode(text)
    except json.JSONDecodeError:
        _unexpected_shape("$.content[0].text", started=started)
    return value


def _wire_error(body: bytes) -> WireErrorBody:
    try:
        return msgspec.json.decode(body, type=WireErrorBody, strict=True)
    except (msgspec.DecodeError, TypeError, ValueError):
        return WireErrorBody()


def _unexpected_shape(
    error_path: str, *, started: float, clip_count: int | None = None
) -> NoReturn:
    fields: dict[str, object] = {"path": "mcp:audio-create", "error_path": error_path}
    if clip_count is not None:
        fields["clip_count"] = clip_count
    logger.warning("suno.unexpected_answer", **fields)
    error = SunoUnavailable()
    log_call("POST", "mcp:audio-create", None, started, error)
    raise error from None
