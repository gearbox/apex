"""Contract tests for the generic Streamable HTTP MCP client."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import httpx
import pytest
from structlog.testing import capture_logs

from src.integrations.mcp.client import McpHttpClient, _SseReader
from src.integrations.mcp.errors import McpHttpError, McpProtocolError, McpTransportError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_URL = "https://mcp.example.test/mcp"
_TOKEN = "secret-bearer-9c2"
_SESSION = "session-private-14"
_ARGUMENTS = {"title": "Hidden title", "idempotency_key": "apex-key-private"}


def _json_response(value: object, *, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(200, json=value, headers=headers)


def _rpc_result(request_id: int, result: object) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    answer_timeout_s: float = 60.0,
    max_body_bytes: int = 1_048_576,
) -> tuple[McpHttpClient, httpx.AsyncClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    http = httpx.AsyncClient(follow_redirects=False, transport=httpx.MockTransport(answer))
    return (
        McpHttpClient(
            http,
            server_label="test-mcp",
            client_name="apex",
            client_version="0.58.2",
            answer_timeout_s=answer_timeout_s,
            max_body_bytes=max_body_bytes,
        ),
        http,
        requests,
    )


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(
        self,
        chunks: list[bytes],
        *,
        keep_open: bool = False,
        silent: bool = False,
        interval_s: float = 0.01,
    ) -> None:
        self.chunks = chunks
        self.keep_open = keep_open
        self.silent = silent
        self.interval_s = interval_s
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk
        while self.keep_open:
            await asyncio.sleep(self.interval_s)
            if not self.silent:
                yield b": keep-alive\n\n"

    async def aclose(self) -> None:
        self.closed = True


def _successful_handler(
    request: httpx.Request,
    *,
    session: str | None = _SESSION,
    result: object | None = None,
    tool_response: httpx.Response | None = None,
) -> httpx.Response:
    if request.method == "DELETE":
        return httpx.Response(204)
    method = json.loads(request.content).get("method")
    if method == "initialize":
        headers = {"content-type": "application/json"}
        if session is not None:
            headers["Mcp-Session-Id"] = session
        return _json_response(
            _rpc_result(1, {"protocolVersion": "2025-11-25", "capabilities": {}}),
            headers=headers,
        )
    if method == "notifications/initialized":
        return httpx.Response(202)
    if method == "tools/call":
        if tool_response is not None:
            return tool_response
        tool_result = {
            "content": [{"type": "text", "text": "ignored content"}],
            "structuredContent": result or {"ok": True},
            "isError": False,
        }
        return _json_response(_rpc_result(2, tool_result))
    raise AssertionError(f"unexpected method: {method}")


async def test_a_call_runs_initialize_initialized_call_then_delete() -> None:
    client, http, requests = _client(_successful_handler)
    async with http:
        answer = await client.call_tool(
            _URL, bearer=_TOKEN, name="audio-create", arguments=_ARGUMENTS
        )

    assert answer.result.structuredContent == {"ok": True}
    assert [request.method for request in requests] == ["POST", "POST", "POST", "DELETE"]
    assert [json.loads(request.content).get("method") for request in requests[:3]] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert requests[-1].headers["Mcp-Session-Id"] == _SESSION


async def test_headers_after_initialize_carry_version_and_session() -> None:
    client, http, requests = _client(_successful_handler)
    async with http:
        await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    for request in requests[1:]:
        assert request.headers["Authorization"] == f"Bearer {_TOKEN}"
        assert request.headers["Accept"] == "application/json, text/event-stream"
        assert request.headers["Content-Type"] == "application/json"
        assert request.headers["MCP-Protocol-Version"] == "2025-11-25"
        assert request.headers["Mcp-Session-Id"] == _SESSION


async def test_no_session_header_when_server_issues_none_and_no_delete() -> None:
    client, http, requests = _client(lambda request: _successful_handler(request, session=None))
    async with http:
        await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert len(requests) == 3
    assert all("Mcp-Session-Id" not in request.headers for request in requests)


async def test_json_answer() -> None:
    client, http, _ = _client(
        lambda request: _successful_handler(request, result={"clip_ids": ["clip-a"]})
    )
    async with http:
        answer = await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert answer.result.structuredContent == {"clip_ids": ["clip-a"]}


async def test_sse_answer_skips_notifications() -> None:
    sse = (
        b": progress message\n\n"
        b'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'
        b'data: {"jsonrpc":"2.0","id":2,"method":"ping","params":{}}\n\n'
        b"event: message\n"
        b'data: {"jsonrpc":"2.0",\n'
        b'data: "id":2,"result":{"structuredContent":{"ok":true}}}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        answer = await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert answer.result.structuredContent == {"ok": True}


async def test_sse_without_matching_id_is_no_response() -> None:
    sse = b'data: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        with pytest.raises(McpProtocolError, match="no_response"):
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})


async def test_sse_answer_returns_while_the_stream_stays_open() -> None:
    stream = _ChunkStream(
        [b'data: {"jsonrpc":"2.0","id":2,"result":{"structuredContent":{"ok":true}}}\n\n'],
        keep_open=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        answer = await asyncio.wait_for(
            client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={}), timeout=3
        )

    assert answer.result.structuredContent == {"ok": True}
    assert stream.closed


async def test_sse_event_split_across_chunks() -> None:
    stream = _ChunkStream(
        [
            b"eve",
            b"nt: message\r",
            b"\n",
            b"da",
            b'ta: {"jsonrpc":"2.0",\r',
            b"\n",
            b'data: "id":2,"result":{"structuredContent":{"ok":true}}}\r',
            b"\n\r",
            b"\n",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        answer = await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})

    assert answer.result.structuredContent == {"ok": True}


def test_sse_trailing_cr_at_close_returns_the_event() -> None:
    reader = _SseReader()

    events = reader.feed(b'data: {"jsonrpc":"2.0","id":2}\r\r')
    events.extend(reader.close())

    assert events == [(None, b'{"jsonrpc":"2.0","id":2}')]


async def test_sse_cr_only_answer_on_an_open_silent_stream_returns() -> None:
    stream = _ChunkStream(
        [b'data: {"jsonrpc":"2.0","id":2,"result":{"structuredContent":{"ok":true}}}\r\r'],
        keep_open=True,
        silent=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        answer = await asyncio.wait_for(
            client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={}), timeout=3
        )

    assert answer.result.structuredContent == {"ok": True}
    assert stream.closed


def test_sse_crlf_split_across_chunks_is_one_line_ending() -> None:
    reader = _SseReader()

    events = reader.feed(b"data: x\r")
    events.extend(reader.feed(b"\n\r\n"))
    events.extend(reader.close())

    assert events == [(None, b"x")]


def test_sse_empty_chunk_keeps_a_pending_lf_skip() -> None:
    reader = _SseReader()

    events = reader.feed(b"data: x\r")
    events.extend(reader.feed(b""))
    events.extend(reader.feed(b"\n\n"))
    events.extend(reader.close())

    assert events == [(None, b"x")]


def test_sse_lone_cr_lines() -> None:
    reader = _SseReader()

    events = reader.feed(b"data: a\rdata: b\r\r")
    events.extend(reader.close())

    assert events == [(None, b"a\nb")]


async def test_sse_priming_event_is_skipped() -> None:
    sse = (
        b"id: evt-0\ndata:\n\n"
        b'data: {"jsonrpc":"2.0","id":2,"result":{"structuredContent":{"ok":true}}}\n\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        answer = await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})

    assert answer.result.structuredContent == {"ok": True}


async def test_sse_non_json_data_is_still_malformed() -> None:
    sse = b"data: hello\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        with pytest.raises(McpProtocolError, match="malformed_message"):
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})


async def test_sse_multibyte_character_split_across_chunks() -> None:
    payload = '{"jsonrpc":"2.0","id":2,"result":{"structuredContent":{"text":"café"}}}'
    encoded = f"data: {payload}\n\n".encode()
    split = encoded.index("é".encode()) + 1
    stream = _ChunkStream([encoded[:split], encoded[split:]])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        answer = await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})

    assert answer.result.structuredContent == {"text": "café"}


async def test_sse_keepalives_without_answer_hit_the_deadline() -> None:
    stream = _ChunkStream([], keep_open=True, interval_s=0.03)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler, answer_timeout_s=0.5)
    async with http:
        with pytest.raises(McpTransportError, match="transport_error"):
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})

    assert stream.closed


async def test_sse_endless_stream_hits_the_byte_cap() -> None:
    stream = _ChunkStream([b":" + b"x" * 128 + b"\n\n"], keep_open=True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler, max_body_bytes=256)
    async with http:
        with pytest.raises(McpProtocolError, match="body_too_large"):
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})

    assert stream.closed


async def test_sse_stream_is_closed_after_the_answer() -> None:
    stream = _ChunkStream(
        [b'data: {"jsonrpc":"2.0","id":2,"result":{"structuredContent":{"ok":true}}}\n\n'],
        keep_open=True,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})

    assert stream.closed


async def test_unsupported_protocol_version_is_refused_before_tools_call() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "initialize":
            return _json_response(
                _rpc_result(1, {"protocolVersion": "2099-01-01"}),
                headers={"Mcp-Session-Id": _SESSION, "content-type": "application/json"},
            )
        return _successful_handler(request)

    client, http, requests = _client(handler)
    async with http:
        with pytest.raises(McpProtocolError, match="unsupported_protocol_version"):
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert all(
        request.method != "POST" or json.loads(request.content).get("method") != "tools/call"
        for request in requests
    )


async def test_jsonrpc_error_keeps_code_not_message() -> None:
    secret_message = "private provider text"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and json.loads(request.content).get("method") == "tools/call":
            return _json_response(
                {"jsonrpc": "2.0", "id": 2, "error": {"code": -32003, "message": secret_message}}
            )
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        with pytest.raises(McpProtocolError) as raised:
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert raised.value.code == -32003
    assert secret_message not in str(raised.value)


@pytest.mark.parametrize("failed_method", ["initialize", "notifications/initialized", "tools/call"])
async def test_non_2xx_on_each_step_is_http_error(failed_method: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(204)
        method = json.loads(request.content).get("method")
        if method == failed_method:
            return httpx.Response(403, json={"reason": "private"}, headers={"Retry-After": "12"})
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        with pytest.raises(McpHttpError) as raised:
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert raised.value.status == 403
    assert raised.value.retry_after == "12"
    assert "private" not in str(raised.value)


async def test_body_over_cap_is_refused() -> None:
    def over_cap(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"123456789", headers={"content-type": "application/json"}
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(over_cap))
    client = McpHttpClient(
        http, server_label="test", client_name="apex", client_version="0", max_body_bytes=8
    )
    async with http:
        with pytest.raises(McpProtocolError, match="body_too_large"):
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})


async def test_transport_failure_hides_url() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed {request.url} {_TOKEN}", request=request)

    client, http, _ = _client(fail)
    async with http:
        with pytest.raises(McpTransportError) as raised:
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert _URL not in str(raised.value)
    assert _TOKEN not in str(raised.value)
    assert raised.value.__cause__ is None


async def test_delete_failure_is_ignored() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(500)
        return _successful_handler(request)

    client, http, _ = _client(handler)
    async with http:
        answer = await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments={})
    assert answer.result.structuredContent == {"ok": True}


async def test_logs_carry_no_url_token_session_or_arguments() -> None:
    client, http, _ = _client(_successful_handler)
    with capture_logs() as logs:
        async with http:
            await client.call_tool(_URL, bearer=_TOKEN, name="audio-create", arguments=_ARGUMENTS)
    rendered = repr(logs)
    for secret in (_URL, _TOKEN, _SESSION, *_ARGUMENTS.values()):
        assert secret not in rendered
    assert [entry["event"] for entry in logs] == ["mcp.call"] * 4
