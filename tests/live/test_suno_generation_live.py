"""Opt-in Suno MCP recording run; paid work is one idempotent creation.

Free: SUNO_LIVE_TOKENS_FILE=/path/suno_tokens.json uv run pytest -m live_suno
Paid: SUNO_LIVE_PAID=1 SUNO_LIVE_TOKENS_FILE=/path/suno_tokens.json uv run pytest -m live_suno

The tokens file is refreshed and atomically updated before any MCP call. Paid recording requires
credits:spend. The success key is kept beside the tokens file for 23 hours so a retry replays the
same two songs without spending credits again.
"""

from __future__ import annotations

import base64
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlsplit

import httpx
import pytest
from uuid_utils.compat import uuid7

from src.integrations.mcp.client import (
    SUPPORTED_PROTOCOL_VERSIONS,
    McpHttpClient,
    McpToolCall,
    _SseReader,
)
from src.integrations.mcp.content import first_text_block
from src.integrations.suno import mcp_creation as mcp_creation_module
from src.integrations.suno.mcp_creation import McpSunoCreator
from src.integrations.suno.oauth import SunoOAuthClient
from src.integrations.suno.port import SunoCreateBody
from src.integrations.suno.transport import build_suno_http_client
from src.studio.constraints import SUNO_SONGS_PER_GENERATION
from tests.live.test_suno_live import _assert_live_scope, _inputs, _write_tokens
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from collections.abc import Mapping

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "suno"
_MCP_URL: Final = "https://api.suno.com/mcp"
_TOKENS_ENV: Final = "SUNO_LIVE_TOKENS_FILE"
_PAID_ENV: Final = "SUNO_LIVE_PAID"
_KEY_FILE_ENV: Final = "SUNO_LIVE_MCP_KEY_FILE"
_SAFE_KEYS: Final = frozenset(
    {"jsonrpc", "protocolVersion", "isError", "type", "status", "code", "reason"}
)
_BODY: Final = SunoCreateBody(
    instrumental=True,
    title="Apex live test",
    style="calm ambient, soft pads",
)
_DURATION_S: Final = 30
_CLIENT_VERSION: Final = version("apex")
_SCOPE_PARAM: Final = re.compile(r'\bscope="([^"\r\n]*)"')

pytestmark = [
    pytest.mark.live_suno,
    pytest.mark.skipif(not os.environ.get(_TOKENS_ENV), reason=f"{_TOKENS_ENV} is not set"),
]


@dataclass(slots=True)
class _Session:
    bearer: str
    protocol_version: str
    session_id: str | None
    next_id: int = 2


def _shape(value: Any, key: str | None = None) -> Any:
    if isinstance(value, dict):
        return {name: _shape(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return {"<list>": len(value), "first": _shape(value[0], key)} if value else []
    if isinstance(value, str):
        return value if key in _SAFE_KEYS else f"<str:{len(value)}>"
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value if key in {"id", "status", "code"} else "<number>"
    return f"<{type(value).__name__}>"


def _save(name: str, value: object) -> None:
    path = _FIXTURES / f"live_mcp_{name}.redacted.json"
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def _content_type(response: httpx.Response) -> str:
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    return media_type if media_type in {"application/json", "text/event-stream"} else "other"


def _rpc_payload(response: httpx.Response, request_id: int) -> dict[str, Any]:
    if len(response.content) > 1_048_576:
        raise AssertionError("MCP live response exceeded the recording cap.")
    content_type = _content_type(response)
    if content_type == "application/json":
        try:
            value = json.loads(response.content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}
    if content_type == "text/event-stream":
        reader = _SseReader()
        for event, data in [*reader.feed(response.content), *reader.close()]:
            if event not in (None, "message"):
                continue
            try:
                value = json.loads(data)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict) and value.get("id") == request_id:
                return value
    return {}


async def _send_rpc(
    http: httpx.AsyncClient,
    *,
    bearer: str,
    method: str,
    request_id: int | None,
    params: Mapping[str, object] | None = None,
    protocol_version: str | None = None,
    session_id: str | None = None,
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if protocol_version is not None:
        headers["MCP-Protocol-Version"] = protocol_version
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id
    payload: dict[str, object] = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        payload["id"] = request_id
    if params is not None:
        payload["params"] = dict(params)
    response = await http.post(_MCP_URL, headers=headers, json=payload)
    await response.aread()
    return response


async def _open_session(http: httpx.AsyncClient, bearer: str) -> tuple[_Session, dict[str, Any]]:
    response = await _send_rpc(
        http,
        bearer=bearer,
        method="initialize",
        request_id=1,
        params={
            "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
            "capabilities": {},
            "clientInfo": {"name": "apex", "version": _CLIENT_VERSION},
        },
    )
    assert response.is_success, f"MCP initialize status={response.status_code}"
    answer = _rpc_payload(response, 1)
    result = answer.get("result")
    assert isinstance(result, dict), "MCP initialize result was not an object"
    protocol_version = result.get("protocolVersion")
    assert isinstance(protocol_version, str), "MCP initialize omitted protocolVersion"
    assert protocol_version in SUPPORTED_PROTOCOL_VERSIONS, "MCP protocol version is unsupported"
    session_id = response.headers.get("mcp-session-id")
    initialized = {
        "protocolVersion": protocol_version,
        "capability_keys": sorted(result.get("capabilities", {}).keys())
        if isinstance(result.get("capabilities"), dict)
        else [],
        "has_session_id": session_id is not None,
        "content_type": _content_type(response),
    }
    session = _Session(bearer, protocol_version, session_id)
    notify = await _send_rpc(
        http,
        bearer=bearer,
        method="notifications/initialized",
        request_id=None,
        protocol_version=protocol_version,
        session_id=session_id,
    )
    assert notify.status_code in {200, 202, 204}, (
        f"MCP initialized notification status={notify.status_code}"
    )
    return session, initialized


async def _session_call(
    http: httpx.AsyncClient,
    session: _Session,
    method: str,
    params: Mapping[str, object] | None = None,
) -> tuple[httpx.Response, dict[str, Any]]:
    request_id = session.next_id
    session.next_id += 1
    response = await _send_rpc(
        http,
        bearer=session.bearer,
        method=method,
        request_id=request_id,
        params=params,
        protocol_version=session.protocol_version,
        session_id=session.session_id,
    )
    return response, _rpc_payload(response, request_id)


async def _close_session(http: httpx.AsyncClient, session: _Session) -> None:
    if session.session_id is None:
        return
    headers = {
        "Authorization": f"Bearer {session.bearer}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        "MCP-Protocol-Version": session.protocol_version,
        "Mcp-Session-Id": session.session_id,
    }
    try:
        response = await http.request("DELETE", _MCP_URL, headers=headers)
        await response.aread()
    except httpx.HTTPError:
        return


def _ui_resource_uri(tool: Mapping[str, Any]) -> str | None:
    meta = tool.get("_meta")
    if not isinstance(meta, dict):
        return None
    for candidate in (meta.get("ui"), meta):
        if not isinstance(candidate, dict):
            continue
        for key in ("resourceUri", "resource_uri", "uri"):
            value = candidate.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _tool_summaries(tools: list[Any]) -> list[dict[str, object]]:
    summaries: list[dict[str, object]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        meta = tool.get("_meta")
        ui = meta.get("ui") if isinstance(meta, dict) else None
        name = tool.get("name")
        summaries.append(
            {
                "name": name if isinstance(name, str) else "<unknown>",
                "has_output_schema": "outputSchema" in tool,
                "has_ui_resource": _ui_resource_uri(tool) is not None,
                "meta_keys": sorted(meta) if isinstance(meta, dict) else [],
                "ui_keys": sorted(ui) if isinstance(ui, dict) else [],
            }
        )
    return summaries


def _domain_hosts(value: Any) -> list[str]:
    hosts: set[str] = set()

    def walk(item: Any, key: str = "") -> None:
        if isinstance(item, dict):
            for name, nested in item.items():
                walk(nested, name.lower())
        elif isinstance(item, list):
            for nested in item:
                walk(nested, key)
        elif "domain" in key and isinstance(item, str):
            parsed = urlsplit(item if "://" in item else f"//{item}")
            if parsed.hostname:
                hosts.add(parsed.hostname.lower())

    walk(value)
    return sorted(hosts)


def _resource_summary(result: Mapping[str, Any]) -> dict[str, object]:
    contents = result.get("contents")
    content_items = contents if isinstance(contents, list) else []
    metadata = result.get("_meta")
    metadata = metadata if isinstance(metadata, dict) else {}
    byte_size = 0
    mime_type: str | None = None
    for item in content_items:
        if not isinstance(item, dict):
            continue
        if mime_type is None and isinstance(item.get("mimeType"), str):
            mime_type = item["mimeType"]
        text = item.get("text")
        if isinstance(text, str):
            byte_size += len(text.encode("utf-8"))
        blob = item.get("blob")
        if isinstance(blob, str):
            try:
                byte_size += len(base64.b64decode(blob, validate=True))
            except ValueError:
                byte_size += len(blob)
    ui = metadata.get("ui")
    ui = ui if isinstance(ui, dict) else {}
    csp = ui.get("csp")
    csp = csp if isinstance(csp, dict) else {}
    permissions = ui.get("permissions")
    permissions = permissions if isinstance(permissions, dict) else {}
    return {
        "mimeType": mime_type,
        "size_bytes": byte_size,
        "meta_keys": sorted(metadata),
        "csp_keys": sorted(csp),
        "permission_keys": sorted(permissions),
        "domain_hosts": _domain_hosts({"csp": csp, "permissions": permissions}),
    }


def _url_hosts(value: Any) -> list[str]:
    hosts: set[str] = set()

    def walk(item: Any) -> None:
        if isinstance(item, dict):
            for nested in item.values():
                walk(nested)
        elif isinstance(item, list):
            for nested in item:
                walk(nested)
        elif isinstance(item, str):
            parsed = urlsplit(item)
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                hosts.add(parsed.hostname.lower())

    walk(value)
    return sorted(hosts)


def _key_path(tokens_path: Path) -> Path:
    return Path(
        os.environ.get(_KEY_FILE_ENV) or tokens_path.with_name("suno_live_mcp_key.txt")
    ).expanduser()


def _paid_key(tokens_path: Path) -> str:
    path = _key_path(tokens_path)
    if path.exists():
        age_seconds = datetime.now(UTC).timestamp() - path.stat().st_mtime
        if 0 <= age_seconds < 23 * 60 * 60:
            key = path.read_text().strip()
            if key.startswith("apex-live-mcp-"):
                return key
    key = f"apex-live-mcp-{uuid7()}"
    temporary = path.with_name(f".{path.name}.new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(key + "\n")
    temporary.replace(path)
    return key


def _answer_record(
    response: httpx.Response, envelope: Mapping[str, Any], *, result_envelope: bool = False
) -> dict[str, object]:
    record: dict[str, object] = {
        "status": response.status_code,
        "content_type": _content_type(response),
    }
    if result_envelope:
        result = envelope.get("result")
        if isinstance(result, dict):
            content = result.get("content")
            blocks = content if isinstance(content, list) else []
            is_error = result.get("isError", False)
            first_text = next(
                (
                    block
                    for block in blocks
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ),
                None,
            )
            record["result"] = {
                "content_block_count": len(blocks),
                "content": (
                    [_content_block_summary(first_text)]
                    if not is_error and first_text is not None
                    else []
                ),
                "structuredContent": _shape(result.get("structuredContent"))
                if "structuredContent" in result
                else None,
                "isError": is_error,
            }
        elif "error" in envelope:
            record["jsonrpc_error"] = _shape(envelope["error"])
        else:
            record["answer"] = _shape(envelope)
    else:
        record["answer"] = _shape(envelope)
    return record


class _RecordingMcp:
    """Retain the redacted tool envelope after the generic client decodes JSON or SSE."""

    def __init__(
        self,
        client: McpHttpClient,
        response_metadata: list[dict[str, object]],
        records: list[dict[str, object]],
    ) -> None:
        self._client = client
        self._response_metadata = response_metadata
        self._records = records

    async def call_tool(self, url: str, **kwargs: Any) -> McpToolCall:
        call = await self._client.call_tool(url, **kwargs)
        metadata = self._response_metadata.pop(0)
        first_text = None if call.result.isError else first_text_block(call.result)
        self._records.append(
            {
                **metadata,
                "result": {
                    "content_block_count": len(call.result.content),
                    "blocks": (
                        [_content_block_outline(block) for block in call.result.content]
                        if not call.result.isError
                        else []
                    ),
                    "content": (
                        [_content_block_summary({"type": "text", "text": first_text})]
                        if first_text is not None
                        else []
                    ),
                    "structuredContent": (
                        _shape(call.result.structuredContent)
                        if call.result.structuredContent is not None
                        else None
                    ),
                    "isError": call.result.isError,
                },
            }
        )
        return call


def _content_block_outline(block: Any) -> dict[str, object]:
    if not isinstance(block, dict):
        try:
            block = json.loads(bytes(block))
        except (TypeError, ValueError, UnicodeDecodeError):
            block = None
    if not isinstance(block, dict) or not isinstance(block.get("type"), str):
        return {"type": "<malformed>", "text_length": None, "starts_with_brace": False}
    block_type = block["type"]
    text = block.get("text")
    if block_type != "text" or not isinstance(text, str):
        return {"type": block_type, "text_length": None, "starts_with_brace": False}
    return {
        "type": block_type,
        "text_length": len(text),
        "starts_with_brace": text.lstrip().startswith("{"),
    }


def _content_block_summary(block: Any) -> dict[str, object]:
    if not isinstance(block, dict) or not isinstance(block.get("type"), str):
        return {"type": "<malformed>"}
    if block["type"] != "text" or not isinstance(block.get("text"), str):
        return {"type": block["type"]}
    text = block["text"]
    leading = text.lstrip()
    summary: dict[str, object] = {
        "type": "text",
        "text_length": len(text),
        "starts_with_brace": leading.startswith("{"),
    }
    try:
        decoded, end = json.JSONDecoder().raw_decode(leading)
    except json.JSONDecodeError:
        summary["leading_json"] = {"decodes": False}
    else:
        keys = decoded if isinstance(decoded, dict) else {}
        summary["leading_json"] = {
            "decodes": True,
            "keys": {
                key: (value if key == "status" and isinstance(value, str) else _value_type(value))
                for key, value in sorted(keys.items())
            },
            "trailing_length": len(leading) - end,
        }
    return summary


def _value_type(value: Any) -> str:
    if isinstance(value, list):
        return f"list[{len(value)}]"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, str):
        return "str"
    if isinstance(value, bool):
        return "bool"
    if value is None:
        return "null"
    return type(value).__name__


async def test_record_suno_mcp_creation_and_free_shapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs()
    settings = hermetic_settings()
    paid = os.environ.get(_PAID_ENV) == "1"

    async with build_suno_http_client(timeout_s=60) as http:
        oauth = SunoOAuthClient(
            http,
            client_id=inputs.identity["client_id"],
            client_secret=inputs.identity["client_secret"],
            redirect_uri=inputs.identity["redirect_uri"],
            metadata_url=settings.suno_auth_server_metadata_url,
            resource=settings.suno_resource,
            scopes=settings.suno_scopes,
        )
        tokens = await oauth.refresh(inputs.refresh_token)
        _write_tokens(inputs.tokens_path, tokens)
        granted_scope = tokens.scope or inputs.scope or ""
        print(  # noqa: T201 - OAuth scope names only
            "granted_scope=" + " ".join(sorted(set(granted_scope.split())))
        )
        if paid and "credits:spend" not in granted_scope.split():
            pytest.fail("paid MCP recording requires a Suno grant containing credits:spend")
        await _assert_live_scope(http, settings, tokens, inputs.scope, generation=paid)

        # Free initialize and UI discovery.
        session, initialize = await _open_session(http, tokens.access)
        _save("initialize", initialize)
        try:
            tools_response, tools_answer = await _session_call(http, session, "tools/list")
            assert tools_response.is_success, f"MCP tools/list status={tools_response.status_code}"
            tools_result = tools_answer.get("result")
            tools = tools_result.get("tools", []) if isinstance(tools_result, dict) else []
            tool_items = [item for item in tools if isinstance(item, dict)]
            audio_wait = next(
                (item for item in tool_items if item.get("name") == "audio-wait"), None
            )
            ui_resource = None
            if isinstance(audio_wait, dict):
                ui_uri = _ui_resource_uri(audio_wait)
                if ui_uri is not None:
                    resource_response, resource_answer = await _session_call(
                        http, session, "resources/read", {"uri": ui_uri}
                    )
                    if resource_response.is_success and isinstance(
                        resource_answer.get("result"), dict
                    ):
                        ui_resource = _resource_summary(resource_answer["result"])
            _save(
                "ui",
                {
                    "tools": _tool_summaries(tool_items),
                    "audio_wait_ui_resource": ui_resource,
                    "audio_wait_result": None,
                },
            )
        finally:
            await _close_session(http, session)

        # Free authorization failure shape; record only status and header presence.
        unauthorized = await _send_rpc(
            http,
            bearer="invalid",
            method="initialize",
            request_id=1,
            params={
                "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
                "capabilities": {},
                "clientInfo": {"name": "apex", "version": _CLIENT_VERSION},
            },
        )
        _save(
            "unauthorized",
            {
                "status": unauthorized.status_code,
                "www_authenticate_present": "www-authenticate" in unauthorized.headers,
            },
        )

        # Free mixed-mode refusal with a fresh key; no content text or arguments are retained.
        mixed_key = f"apex-live-mcp-{uuid7()}"
        mixed_session, _ = await _open_session(http, tokens.access)
        try:
            mixed_response, mixed_answer = await _session_call(
                http,
                mixed_session,
                "tools/call",
                {
                    "name": "audio-create",
                    "arguments": {
                        "idempotency_key": mixed_key,
                        "description": "calm ambient",
                        "style": "ambient",
                    },
                },
            )
            _save("create_mixed_mode", _answer_record(mixed_response, mixed_answer))
        finally:
            await _close_session(http, mixed_session)

        if not paid:
            print(  # noqa: T201 - status labels only
                "initialize=recorded unauthorized=recorded mixed_mode=recorded ui=recorded"
            )
            return

        key = _paid_key(inputs.tokens_path)
        real_arguments = mcp_creation_module.creation_arguments
        monkeypatch.setattr(
            mcp_creation_module,
            "creation_arguments",
            lambda body: {**real_arguments(body), "duration": _DURATION_S},
        )
        create_response_metadata: list[dict[str, object]] = []
        create_records: list[dict[str, object]] = []
        insufficient_scope: list[str] = []

        async def capture_paid_create(response: httpx.Response) -> None:
            try:
                request = json.loads(response.request.content)
            except (UnicodeDecodeError, json.JSONDecodeError):
                return
            params = request.get("params")
            if not isinstance(params, dict) or params.get("name") != "audio-create":
                return
            if response.status_code == 403:
                auth = response.headers.get("www-authenticate", "")
                if 'error="insufficient_scope"' in auth:
                    match = _SCOPE_PARAM.search(auth)
                    if match:
                        insufficient_scope.extend(match.group(1).split())
                    return
            create_response_metadata.append(
                {"status": response.status_code, "content_type": _content_type(response)}
            )

        http.event_hooks["response"].append(capture_paid_create)
        creator = McpSunoCreator(
            _RecordingMcp(
                McpHttpClient(
                    http,
                    server_label="suno",
                    client_name="apex",
                    client_version=_CLIENT_VERSION,
                ),
                create_response_metadata,
                create_records,
            ),
            url=_MCP_URL,
            max_clips=SUNO_SONGS_PER_GENERATION,
        )
        try:
            creation = await creator.create_song(tokens.access, _BODY, idempotency_key=key)
        except Exception:
            if insufficient_scope:
                pytest.fail("Suno MCP requires additional scopes: " + " ".join(insufficient_scope))
            raise
        finally:
            if create_records:
                _save("create_ok", create_records[-1])
        assert len(creation.clip_ids) == 2, "paid audio-create did not return two clips"
        assert create_records, "paid audio-create response was not captured"

        # Check creation argument names against Suno's advertised input schema.
        list_session, _ = await _open_session(http, tokens.access)
        try:
            tools_response, tools_answer = await _session_call(http, list_session, "tools/list")
            assert tools_response.is_success, f"MCP tools/list status={tools_response.status_code}"
            tools_result = tools_answer.get("result")
            tools = tools_result.get("tools", []) if isinstance(tools_result, dict) else []
            audio_create = next(
                (
                    tool
                    for tool in tools
                    if isinstance(tool, dict) and tool.get("name") == "audio-create"
                ),
                None,
            )
            assert isinstance(audio_create, dict), "Suno did not list audio-create"
            schema = audio_create.get("inputSchema")
            properties = schema.get("properties") if isinstance(schema, dict) else None
            assert isinstance(properties, dict), "audio-create has no inputSchema properties"
            expected_keys = set(real_arguments(_BODY)) | {"duration", "idempotency_key"}
            assert expected_keys <= properties.keys(), (
                "audio-create schema does not match Apex arguments"
            )
        finally:
            await _close_session(http, list_session)

        # Reuse the success key with different input; Suno refuses this without charging credits.
        conflict_body = SunoCreateBody(
            instrumental=True,
            title="Apex live test conflict",
            style=_BODY.style,
        )
        conflict_args = {**real_arguments(conflict_body), "duration": _DURATION_S}
        conflict_args["idempotency_key"] = key
        conflict_session, _ = await _open_session(http, tokens.access)
        try:
            conflict_response, conflict_answer = await _session_call(
                http,
                conflict_session,
                "tools/call",
                {"name": "audio-create", "arguments": conflict_args},
            )
            _save("create_conflict", _answer_record(conflict_response, conflict_answer))
        finally:
            await _close_session(http, conflict_session)

        # audio-wait metadata only: resource hosts are stored without URLs or query strings.
        wait_session, _ = await _open_session(http, tokens.access)
        try:
            wait_response, wait_answer = await _session_call(
                http,
                wait_session,
                "tools/call",
                {"name": "audio-wait", "arguments": {"ids": list(creation.clip_ids)}},
            )
            wait_result = wait_answer.get("result")
            wait_meta = wait_result.get("_meta") if isinstance(wait_result, dict) else None
            wait_summary = {
                "status": wait_response.status_code,
                "meta_keys": sorted(wait_meta) if isinstance(wait_meta, dict) else [],
                "url_hosts": _url_hosts(wait_meta),
            }
            ui_value = json.loads((_FIXTURES / "live_mcp_ui.redacted.json").read_text())
            ui_value["audio_wait_result"] = wait_summary
            _save("ui", ui_value)
        finally:
            await _close_session(http, wait_session)

    print(  # noqa: T201 - counts and statuses only
        f"clips={len(creation.clip_ids)} create_status={create_records[-1].get('status')} "
        f"conflict_status={conflict_response.status_code} ui_status={wait_response.status_code}"
    )
