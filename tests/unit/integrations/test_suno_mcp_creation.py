"""Contract tests for Suno's MCP creation adapter."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import msgspec
import pytest
from structlog.testing import capture_logs

from src.integrations.mcp.client import McpToolCall
from src.integrations.mcp.errors import McpHttpError
from src.integrations.mcp.wire import ToolResult
from src.integrations.suno.errors import (
    SunoFeatureNotOnPlan,
    SunoIdempotencyConflict,
    SunoInsufficientScope,
    SunoRateLimited,
    SunoRequestRefused,
    SunoUnauthorized,
    SunoUnavailable,
    SunoVoiceNotFound,
)
from src.integrations.suno.mcp_creation import McpSunoCreator
from src.integrations.suno.port import SunoCreateBody, SunoCreateControls

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.integrations.mcp.client import McpToolCaller

_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "suno"
_TOKEN = "private-token"
_KEY = "apex-sg-private-key"
_BODY = SunoCreateBody(
    instrumental=False,
    title="Private title",
    style="quiet folk",
    lyrics="private lyrics",
    controls=SunoCreateControls(style_influence=0.8, weirdness=0.4, variety=2),
)
_CREATION: dict[str, object] = {
    "id": "clip-a",
    "clip_ids": ["clip-a", "clip-b"],
    "status": "submitted",
}


class _FakeMcp:
    def __init__(self, result: ToolResult, failure: Exception | None = None) -> None:
        self.result = result
        self.failure = failure
        self.calls: list[tuple[str, str, Mapping[str, object]]] = []

    async def call_tool(
        self,
        url: str,
        *,
        bearer: str,
        name: str,
        arguments: Mapping[str, object],
    ) -> McpToolCall:
        self.calls.append((url, bearer, dict(arguments)))
        assert name == "audio-create"
        if self.failure is not None:
            raise self.failure
        return McpToolCall(self.result, "2025-11-25")


if TYPE_CHECKING:
    _: McpToolCaller = _FakeMcp(ToolResult())


def _raw_block(block: dict[str, object]) -> msgspec.Raw:
    return msgspec.Raw(msgspec.json.encode(block))


def _text_result(texts: list[str]) -> ToolResult:
    return ToolResult(content=[_raw_block({"type": "text", "text": value}) for value in texts])


def _creator(
    structured: dict[str, object] | None = None,
    *,
    result: ToolResult | None = None,
    max_clips: int = 2,
) -> tuple[McpSunoCreator, _FakeMcp]:
    mcp = _FakeMcp(result or ToolResult(structuredContent=structured))
    return McpSunoCreator(mcp, url="https://api.suno.com/mcp", max_clips=max_clips), mcp


def _create_text(*, trailing: str = "") -> str:
    answer = {
        **_CREATION,
        "created_at": "2026-12-10T10:11:12Z",
        "idempotency_replayed": True,
    }
    return json.dumps(answer, separators=(",", ":")) + trailing


async def test_recorded_success_yields_two_clips_and_unknown_replay() -> None:
    fixture = json.loads((_FIXTURES / "live_mcp_create_ok.redacted.json").read_text())
    recorded_result = fixture["result"]
    assert recorded_result["isError"] is False
    assert recorded_result["structuredContent"] is None
    recorded_blocks = recorded_result["content"]
    assert recorded_result["content_block_count"] == 3
    assert len(recorded_blocks) == 1
    recorded_block = recorded_blocks[0]
    assert recorded_block["type"] == "text"
    assert recorded_block["starts_with_brace"] is True
    recorded_json = recorded_block["leading_json"]
    assert recorded_json["decodes"] is True

    text = _create_text(trailing=" This is explanatory prose for an AI client.")
    result = _text_result([text])
    decoded = json.JSONDecoder().raw_decode(text)
    actual_keys = {key: type(value).__name__ for key, value in decoded[0].items()}
    assert set(actual_keys) == set(recorded_json["keys"])
    expected_types = {
        key: (
            "list"
            if kind.startswith("list[")
            else "str"
            if key == "status" and kind not in {"bool", "int", "float", "null", "object"}
            else kind
        )
        for key, kind in recorded_json["keys"].items()
    }
    assert actual_keys == expected_types
    assert decoded[1] < len(text)

    creator, mcp = _creator(result=result)
    creation = await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert (creation.id, creation.clip_ids, creation.status, creation.replayed) == (
        "clip-a",
        ("clip-a", "clip-b"),
        "submitted",
        None,
    )
    url, token, arguments = mcp.calls[0]
    assert url == "https://api.suno.com/mcp"
    assert token == _TOKEN
    assert list(arguments) == [
        "title",
        "style",
        "lyrics",
        "instrumental",
        "controls",
        "idempotency_key",
    ]
    assert arguments["controls"] == {
        "style_influence": 0.8,
        "weirdness": 0.4,
        "variety": 2,
    }
    assert arguments["idempotency_key"] == _KEY


async def test_text_answer_with_trailing_prose_yields_clips() -> None:
    creator, _ = _creator(result=_text_result([_create_text(trailing=" Here is what to do next.")]))

    creation = await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert creation.clip_ids == ("clip-a", "clip-b")


async def test_one_clip_is_accepted() -> None:
    creator, _ = _creator({**_CREATION, "clip_ids": ["clip-a"]})

    creation = await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert creation.clip_ids == ("clip-a",)


async def test_structured_content_is_preferred_when_present() -> None:
    result = ToolResult(
        content=[msgspec.Raw(b"this is not a valid block")],
        structuredContent=_CREATION,
    )
    creator, _ = _creator(result=result)

    creation = await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert creation.clip_ids == ("clip-a", "clip-b")


@pytest.mark.parametrize(
    ("texts", "structured", "error_path"),
    [
        ([], None, "$.content"),
        (["  [1,2]"], None, "$.content[0].text"),
        (["prose first " + _create_text(), _create_text()], None, "$.content[0].text"),
        (['{"id":"clip-a"'], None, "$.content[0].text"),
        ([json.dumps({"id": "clip-a", "status": "submitted"})], None, "$.clip_ids"),
    ],
)
async def test_text_answer_unexpected_shapes_are_unavailable(
    texts: list[str], structured: dict[str, object] | None, error_path: str
) -> None:
    result = ToolResult(
        content=[_raw_block({"type": "text", "text": value}) for value in texts],
        structuredContent=structured,
    )
    creator, _ = _creator(result=result)

    with capture_logs() as logs, pytest.raises(SunoUnavailable):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    unexpected = next(entry for entry in logs if entry["event"] == "suno.unexpected_answer")
    assert unexpected["error_path"] == error_path


async def test_trailing_prose_never_reaches_logs() -> None:
    prose = "PRIVATE_TRAILING_PROSE_DO_NOT_LOG"
    creator, _ = _creator(result=_text_result([_create_text(trailing=prose)]))

    with capture_logs() as logs:
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    rendered = repr(logs)
    assert prose not in rendered
    assert "clip-a" not in rendered
    assert "clip-b" not in rendered


async def test_only_the_first_text_block_is_read() -> None:
    private = "PRIVATE_SECOND_BLOCK_DO_NOT_READ"
    result = ToolResult(
        content=[
            _raw_block({"type": "text", "text": _create_text()}),
            _raw_block({"type": "text", "text": private}),
            msgspec.Raw(b"malformed later block"),
        ]
    )
    creator, _ = _creator(result=result)

    with capture_logs() as logs:
        creation = await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert creation.clip_ids == ("clip-a", "clip-b")
    assert private not in repr(logs)


async def test_tool_error_is_request_refused_without_reading_text() -> None:
    fixture = json.loads((_FIXTURES / "live_mcp_create_mixed_mode.redacted.json").read_text())
    result_shape = fixture["answer"]["result"]
    assert result_shape["isError"] is True
    assert result_shape["content"]["first"]["type"] == "text"
    result = ToolResult(
        content=[_raw_block({"type": "text", "text": "PRIVATE_TOOL_ERROR_TEXT"})],
        isError=True,
    )
    creator, _ = _creator(result=result)

    with capture_logs() as logs, pytest.raises(SunoRequestRefused) as raised:
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert raised.value.suno_code is None
    rendered = repr(logs)
    assert "PRIVATE_TOOL_ERROR_TEXT" not in rendered
    assert "suno_request_refused" in rendered


@pytest.mark.parametrize(
    ("status", "www_authenticate", "retry_after", "body", "voice_id", "error_type"),
    [
        (401, None, None, b"", None, SunoUnauthorized),
        (403, 'Bearer error="insufficient_scope"', None, b"", None, SunoInsufficientScope),
        (429, None, "17", b"", None, SunoRateLimited),
        (500, None, None, b"", None, SunoUnavailable),
        (404, None, None, b'{"code":"voice_not_found"}', "voice-a", SunoVoiceNotFound),
        (403, None, None, b'{"code":"feature_not_on_plan"}', None, SunoFeatureNotOnPlan),
        (409, None, None, b"", None, SunoIdempotencyConflict),
    ],
)
async def test_http_refusals_map_to_suno_errors(
    status: int,
    www_authenticate: str | None,
    retry_after: str | None,
    body: bytes,
    voice_id: str | None,
    error_type: type[Exception],
) -> None:
    mcp = _FakeMcp(
        ToolResult(),
        McpHttpError(
            status,
            www_authenticate=www_authenticate,
            retry_after=retry_after,
            body=body,
        ),
    )
    creator = McpSunoCreator(mcp, url="https://api.suno.com/mcp", max_clips=2)
    body_value = (
        _BODY
        if voice_id is None
        else SunoCreateBody(
            instrumental=False,
            title="Private title",
            style="quiet folk",
            lyrics="private lyrics",
            voice_id=voice_id,
            controls=_BODY.controls,
        )
    )

    with pytest.raises(error_type) as raised:
        await creator.create_song(_TOKEN, body_value, idempotency_key=_KEY)

    if status == 429:
        assert isinstance(raised.value, SunoRateLimited)
        assert raised.value.retry_after == 17


async def test_mcp_tool_machine_refusal_maps_from_structured_fields() -> None:
    creator, _ = _creator(
        result=ToolResult(isError=True, structuredContent={"status": 403, "code": "plan_required"})
    )

    with pytest.raises(SunoFeatureNotOnPlan):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)


def test_max_clips_must_be_positive() -> None:
    with pytest.raises(ValueError, match="max_clips"):
        McpSunoCreator(_FakeMcp(ToolResult()), url="https://api.suno.com/mcp", max_clips=0)


async def test_more_clips_than_allowed_is_unavailable() -> None:
    creator, _ = _creator({**_CREATION, "clip_ids": ["a", "b", "c"]}, max_clips=2)

    with capture_logs() as logs, pytest.raises(SunoUnavailable):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    unexpected = next(entry for entry in logs if entry["event"] == "suno.unexpected_answer")
    assert unexpected["clip_count"] == 3


@pytest.mark.parametrize(
    ("clip_ids", "error_path"),
    [([], "$.clip_ids"), (["clip-a", "clip-a"], "$.clip_ids"), (["bad/id"], "$.clip_ids[0]")],
)
async def test_invalid_clip_ids_are_unavailable(clip_ids: list[str], error_path: str) -> None:
    creator, _ = _creator({**_CREATION, "clip_ids": clip_ids})

    with capture_logs() as logs, pytest.raises(SunoUnavailable):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    unexpected = next(entry for entry in logs if entry["event"] == "suno.unexpected_answer")
    assert unexpected["error_path"] == error_path


async def test_arguments_are_byte_identical_across_calls() -> None:
    creator, mcp = _creator(_CREATION)
    for _ in range(2):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    first, second = mcp.calls
    assert (
        json.dumps(first[2], separators=(",", ":")).encode()
        == json.dumps(second[2], separators=(",", ":")).encode()
    )
