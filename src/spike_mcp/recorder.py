"""Path-scoped request recorder, with no credentials or tool arguments."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl

import structlog
from litestar.enums import ScopeType
from litestar.middleware.base import AbstractMiddleware

if TYPE_CHECKING:
    from litestar.types import Receive, Scope, Send
    from litestar.types.asgi_types import Message, ReceiveMessage

logger = structlog.get_logger(__name__)


def spike_path(path: str) -> bool:
    return (
        path == "/mcp"
        or path.startswith(("/mcp/", "/_mcp/", "/oauth/", "/.well-known/oauth-"))
        or path == "/.well-known/openid-configuration"
    )


class SpikeRecorder(AbstractMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != ScopeType.HTTP or not spike_path(path):
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = 500
        headers = dict(scope.get("headers", []))
        body = bytearray()

        async def receive_recording() -> ReceiveMessage:
            message = await receive()
            if path == "/mcp" and message["type"] == "http.request" and len(body) < 65536:
                body.extend(message.get("body", b"")[: 65536 - len(body)])
            return message

        async def send_recording(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                if path == "/mcp" and status == 401:
                    from src.core.config import get_settings

                    challenge = (
                        'Bearer resource_metadata="'
                        + get_settings().mcp_spike_issuer
                        + '/.well-known/oauth-protected-resource/mcp", scope="studio:read"'
                    )
                    message["headers"] = [
                        *message.get("headers", []),
                        (b"www-authenticate", challenge.encode()),
                    ]
            await send(message)

        try:
            await self.app(scope, receive_recording, send_recording)
        finally:
            rpc: dict[str, Any] = {}
            if path == "/mcp" and body:
                try:
                    payload = json.loads(body)
                    if isinstance(payload, dict):
                        method = payload.get("method")
                        if isinstance(method, str):
                            rpc["rpc_method"] = method
                        if method == "initialize" and isinstance(payload.get("params"), dict):
                            params = payload["params"]
                            rpc.update(
                                protocol_version=params.get("protocolVersion"),
                                client_info=params.get("clientInfo"),
                                capabilities=params.get("capabilities"),
                            )
                except (ValueError, UnicodeDecodeError):
                    pass

            def header(name: bytes) -> str:
                return headers.get(name, b"").decode("latin-1")

            logger.info(
                "mcp_spike.request",
                method=scope.get("method"),
                path=path,
                status=status,
                duration_ms=round((time.perf_counter() - start) * 1000, 2),
                host=header(b"host"),
                origin=header(b"origin"),
                user_agent=header(b"user-agent"),
                accept=header(b"accept"),
                content_type=header(b"content-type"),
                mcp_protocol_version=header(b"mcp-protocol-version"),
                session_id_present=b"mcp-session-id" in headers,
                authorization_present=b"authorization" in headers,
                query_names=sorted(
                    {
                        name
                        for name, _ in parse_qsl(
                            scope.get("query_string", b"").decode("utf-8", errors="replace"),
                            keep_blank_values=True,
                        )
                    }
                ),
                **rpc,
            )
