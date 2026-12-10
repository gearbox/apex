"""A minimal Streamable HTTP MCP client with one short session per tool call."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import httpx
import msgspec
import structlog

from src.integrations.mcp.errors import (
    McpError,
    McpHttpError,
    McpProtocolError,
    McpTransportError,
)
from src.integrations.mcp.wire import (
    InitializeResult,
    JsonRpcResponse,
    ToolResult,
    _JsonRpcResponseObject,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

__all__ = [
    "SUPPORTED_PROTOCOL_VERSIONS",
    "McpHttpClient",
    "McpToolCall",
]

logger = structlog.get_logger(__name__)

SUPPORTED_PROTOCOL_VERSIONS: Final = ("2025-11-25", "2025-06-18", "2025-03-26")
"""The first version is offered; only these versions are accepted from a server."""

_MAX_CONTENT_TYPE: Final = frozenset({"application/json", "text/event-stream"})


@dataclass(frozen=True, slots=True)
class McpToolCall:
    result: ToolResult
    protocol_version: str


class McpHttpClient:
    """Call one tool on a Streamable HTTP MCP server using one short-lived session."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        server_label: str,
        client_name: str,
        client_version: str,
        max_body_bytes: int = 1_048_576,
    ) -> None:
        self._http = http
        self._server_label = server_label
        self._client_name = client_name
        self._client_version = client_version
        self._max_body_bytes = max_body_bytes

    async def call_tool(
        self,
        url: str,
        *,
        bearer: str,
        name: str,
        arguments: Mapping[str, object],
    ) -> McpToolCall:
        """Initialize, call a tool, then best-effort delete the issued session."""
        base_headers = {
            "Authorization": f"Bearer {bearer}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        session_id: str | None = None
        protocol_version: str | None = None
        try:
            init_request_id = 1
            init_payload = {
                "jsonrpc": "2.0",
                "id": init_request_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
                    "capabilities": {},
                    "clientInfo": {
                        "name": self._client_name,
                        "version": self._client_version,
                    },
                },
            }
            _, init_headers, _, init_result = await self._exchange(
                url,
                "POST",
                "initialize",
                base_headers,
                json_body=init_payload,
                decode=lambda body, headers: self._initialize_answer(
                    body, headers, init_request_id
                ),
            )
            session_id = init_headers.get("mcp-session-id")
            if not isinstance(init_result, InitializeResult):
                raise McpProtocolError("malformed_message")
            protocol_version = init_result.protocolVersion

            session_headers = {
                **base_headers,
                "MCP-Protocol-Version": protocol_version,
            }
            if session_id is not None:
                session_headers["Mcp-Session-Id"] = session_id

            await self._exchange(
                url,
                "POST",
                "notifications/initialized",
                session_headers,
                json_body={"jsonrpc": "2.0", "method": "notifications/initialized"},
                allowed_statuses=frozenset({200, 202, 204}),
                ignore_body=True,
            )

            tool_request_id = 2
            _, _, _, result = await self._exchange(
                url,
                "POST",
                "tools/call",
                session_headers,
                json_body={
                    "jsonrpc": "2.0",
                    "id": tool_request_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": dict(arguments)},
                },
                decode=lambda body, headers: self._tool_answer(body, headers, tool_request_id),
            )
            if not isinstance(result, ToolResult):
                raise McpProtocolError("malformed_message")
            return McpToolCall(result=result, protocol_version=protocol_version)
        finally:
            if session_id is not None and protocol_version is not None:
                await self._delete(url, base_headers, protocol_version, session_id)

    async def _delete(
        self, url: str, base_headers: Mapping[str, str], protocol_version: str, session_id: str
    ) -> None:
        headers = {
            **base_headers,
            "MCP-Protocol-Version": protocol_version,
            "Mcp-Session-Id": session_id,
        }
        try:
            await self._exchange(
                url,
                "DELETE",
                "session.delete",
                headers,
                ignore_body=True,
                cleanup=True,
            )
        except McpError:
            return

    async def _exchange[T](
        self,
        url: str,
        method: str,
        rpc_method: str,
        headers: Mapping[str, str],
        *,
        json_body: Mapping[str, object] | None = None,
        allowed_statuses: frozenset[int] | None = None,
        ignore_body: bool = False,
        cleanup: bool = False,
        decode: Callable[[bytes, httpx.Headers], T] | None = None,
    ) -> tuple[int, httpx.Headers, bytes, T | None]:
        started = time.monotonic()
        status: int | None = None
        error: str | None = None
        try:
            request = self._http.build_request(
                method,
                url,
                headers=dict(headers),
                json=None if json_body is None else dict(json_body),
            )
            response = await self._http.send(request, stream=True)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            error = "transport_error"
            _log_call(self._server_label, rpc_method, status, started, error, debug=cleanup)
            raise McpTransportError() from None
        except asyncio.CancelledError:
            error = "transport_error"
            _log_call(self._server_label, rpc_method, status, started, error, debug=cleanup)
            raise

        response_headers = httpx.Headers(response.headers)
        status = response.status_code
        try:
            if not response.is_success:
                body = await self._read_limited(response)
                error = f"http_{status}"
                raise McpHttpError(
                    status,
                    www_authenticate=response.headers.get("www-authenticate"),
                    retry_after=response.headers.get("retry-after"),
                    body=body,
                )
            if allowed_statuses is not None and status not in allowed_statuses:
                error = "malformed_message"
                raise McpProtocolError("malformed_message")
            body = b"" if ignore_body else await self._read_limited(response)
            decoded = None if decode is None or ignore_body else decode(body, response_headers)
        except McpError as exc:
            if error is None:
                error = _error_name(exc)
            raise
        except asyncio.CancelledError:
            error = "transport_error"
            raise
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            error = "transport_error"
            raise McpTransportError() from None
        else:
            return status, response_headers, body, decoded
        finally:
            try:
                await response.aclose()
            except (httpx.HTTPError, httpx.StreamError):
                if error is None:
                    error = "transport_error"
            _log_call(
                self._server_label,
                rpc_method,
                status,
                started,
                error,
                debug=cleanup,
            )

    async def _read_limited(self, response: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > self._max_body_bytes:
                raise McpProtocolError("body_too_large")
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _answer(body: bytes, headers: httpx.Headers, request_id: int) -> JsonRpcResponse:
        content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in _MAX_CONTENT_TYPE:
            raise McpProtocolError("unexpected_content_type")
        if content_type == "application/json":
            answer = _decode_rpc_response(_decode_json(body))
            if answer.id != request_id:
                raise McpProtocolError("no_response")
            if answer.error is not None:
                raise McpProtocolError("jsonrpc_error", code=answer.error.code)
            return answer

        for event, data in _sse_events(body):
            if event not in (None, "message"):
                continue
            candidate = _decode_json(data)
            if not isinstance(candidate, dict):
                raise McpProtocolError("malformed_message")
            # Notifications and server requests are skipped regardless of their ids.
            if "method" in candidate or candidate.get("id") != request_id:
                continue
            answer = _decode_rpc_response(candidate)
            if answer.error is not None:
                raise McpProtocolError("jsonrpc_error", code=answer.error.code)
            return answer
        raise McpProtocolError("no_response")

    @classmethod
    def _initialize_answer(
        cls, body: bytes, headers: httpx.Headers, request_id: int
    ) -> InitializeResult:
        answer = cls._answer(body, headers, request_id)
        if answer.error is not None:
            raise McpProtocolError("jsonrpc_error", code=answer.error.code)
        if answer.result is None:
            raise McpProtocolError("malformed_message")
        try:
            result = msgspec.json.decode(bytes(answer.result), type=InitializeResult, strict=True)
        except (msgspec.DecodeError, TypeError, ValueError):
            raise McpProtocolError("malformed_message") from None
        if result.protocolVersion not in SUPPORTED_PROTOCOL_VERSIONS:
            raise McpProtocolError("unsupported_protocol_version")
        return result

    @classmethod
    def _tool_answer(cls, body: bytes, headers: httpx.Headers, request_id: int) -> ToolResult:
        answer = cls._answer(body, headers, request_id)
        if answer.error is not None:
            raise McpProtocolError("jsonrpc_error", code=answer.error.code)
        if answer.result is None:
            raise McpProtocolError("malformed_message")
        try:
            return msgspec.json.decode(bytes(answer.result), type=ToolResult, strict=True)
        except (msgspec.DecodeError, TypeError, ValueError):
            raise McpProtocolError("malformed_message") from None


def _decode_json(body: bytes) -> object:
    try:
        return msgspec.json.decode(body)
    except (msgspec.DecodeError, TypeError, ValueError):
        raise McpProtocolError("malformed_message") from None


def _decode_rpc_response(candidate: object) -> JsonRpcResponse:
    try:
        value = msgspec.convert(candidate, _JsonRpcResponseObject, strict=True)
        raw_result = (
            None if value.result is None else msgspec.Raw(msgspec.json.encode(value.result))
        )
        return JsonRpcResponse(
            jsonrpc=value.jsonrpc,
            id=value.id,
            result=raw_result,
            error=value.error,
        )
    except (msgspec.DecodeError, TypeError, ValueError):
        raise McpProtocolError("malformed_message") from None


def _sse_events(body: bytes) -> list[tuple[str | None, bytes]]:
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise McpProtocolError("malformed_message") from None
    events: list[tuple[str | None, bytes]] = []
    event: str | None = None
    data: list[str] = []

    def finish() -> None:
        nonlocal event, data
        if data:
            events.append((event, "\n".join(data).encode("utf-8")))
        event = None
        data = []

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line == "":
            finish()
        elif line.startswith(":"):
            continue
        else:
            field, separator, value = line.partition(":")
            if not separator:
                value = ""
            elif value.startswith(" "):
                value = value[1:]
            if field == "event":
                event = value
            elif field == "data":
                data.append(value)
    finish()
    return events


def _error_name(error: McpError) -> str:
    if isinstance(error, McpHttpError):
        return f"http_{error.status}"
    if isinstance(error, McpProtocolError):
        return error.reason
    return "transport_error"


def _log_call(
    server: str,
    method: str,
    status: int | None,
    started: float,
    error: str | None,
    *,
    debug: bool,
) -> None:
    log = logger.debug if debug else (logger.info if error is None else logger.warning)
    log(
        "mcp.call",
        server=server,
        method=method,
        status=status,
        duration_ms=round((time.monotonic() - started) * 1000),
        error=error,
    )
