"""Suno song creation through its MCP ``audio-create`` tool."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Final, NoReturn

import msgspec
import structlog

from src.integrations.mcp.errors import McpError
from src.integrations.suno.creation_body import creation_arguments
from src.integrations.suno.errors import SunoUnavailable
from src.integrations.suno.http_client import log_call
from src.integrations.suno.port import SunoCreation
from src.integrations.suno.wire import WireCreation
from src.studio.constraints import SUNO_SONGS_PER_GENERATION

if TYPE_CHECKING:
    from src.integrations.mcp.client import McpHttpClient
    from src.integrations.suno.port import SunoCreateBody

__all__ = ["McpSunoCreator"]

logger = structlog.get_logger(__name__)
_CLIP_ID: Final = re.compile(r"\A[A-Za-z0-9-]{1,64}\Z")
_ERROR_PATH: Final = re.compile(r" - at `(\$[^`]*)`$")


class McpSunoCreator:
    """``SunoCreationPort`` over Suno's MCP endpoint. Only ``audio-create`` is used."""

    def __init__(self, mcp: McpHttpClient, *, url: str) -> None:
        self._mcp = mcp
        self._url = url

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
        except McpError as exc:
            # TODO(P0): map errors from the recorded live MCP fixtures after the owner run.
            error = SunoUnavailable()
            log_call("POST", "mcp:audio-create", getattr(exc, "status", None), started, error)
            raise error from None

        result = call.result
        if result.isError:
            # TODO(P0): map tool-error machine fields from the recorded live fixtures.
            error = SunoUnavailable()
            log_call("POST", "mcp:audio-create", None, started, error)
            raise error
        if result.structuredContent is None:
            _unexpected_shape("$", started=started)

        try:
            wire = msgspec.convert(result.structuredContent, WireCreation, strict=True)
        except (msgspec.DecodeError, TypeError, ValueError) as exc:
            match = _ERROR_PATH.search(str(exc))
            _unexpected_shape(match.group(1) if match else "$", started=started)

        clip_ids = wire.clip_ids
        if clip_ids is None:
            _unexpected_shape("$.clip_ids", started=started)
        if not 1 <= len(clip_ids) <= SUNO_SONGS_PER_GENERATION:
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
