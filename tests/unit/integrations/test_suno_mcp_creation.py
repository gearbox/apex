"""Success-path tests for Suno's MCP creation adapter."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import msgspec
import pytest
from structlog.testing import capture_logs

from src.integrations.mcp.client import McpToolCall
from src.integrations.mcp.wire import ToolResult
from src.integrations.suno.errors import SunoUnavailable
from src.integrations.suno.mcp_creation import McpSunoCreator
from src.integrations.suno.port import SunoCreateBody, SunoCreateControls

if TYPE_CHECKING:
    from collections.abc import Mapping

_TOKEN = "private-token"
_KEY = "apex-sg-private-key"
_BODY = SunoCreateBody(
    instrumental=False,
    title="Private title",
    style="quiet folk",
    lyrics="private lyrics",
    controls=SunoCreateControls(style_influence=0.8, weirdness=0.4, variety=2),
)
_CREATION = {
    "id": "clip-a",
    "clip_ids": ["clip-a", "clip-b"],
    "status": "submitted",
}


class _FakeMcp:
    def __init__(self, result: ToolResult) -> None:
        self.result = result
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
        return McpToolCall(self.result, "2025-11-25")


def _creator(structured: dict[str, object] | None) -> tuple[McpSunoCreator, _FakeMcp]:
    result = ToolResult(structuredContent=structured)
    mcp = _FakeMcp(result)
    return McpSunoCreator(mcp, url="https://api.suno.com/mcp"), mcp


async def test_recorded_success_yields_two_clips_and_unknown_replay() -> None:
    creator, mcp = _creator(_CREATION)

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


async def test_one_clip_is_accepted() -> None:
    creator, _ = _creator({**_CREATION, "clip_ids": ["clip-a"]})

    creation = await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert creation.clip_ids == ("clip-a",)


@pytest.mark.parametrize(
    ("clip_ids", "error_path", "clip_count"),
    [
        (None, "$.clip_ids", None),
        ([], "$.clip_ids", 0),
        (["clip-a", "clip-b", "clip-c"], "$.clip_ids", 3),
        (["clip-a", "clip-a"], "$.clip_ids", None),
        (["bad/id"], "$.clip_ids[0]", None),
    ],
)
async def test_invalid_clip_ids_are_unavailable(
    clip_ids: list[str] | None, error_path: str, clip_count: int | None
) -> None:
    value = dict(_CREATION)
    if clip_ids is None:
        value.pop("clip_ids")
    else:
        value["clip_ids"] = clip_ids
    creator, _ = _creator(value)

    with capture_logs() as logs, pytest.raises(SunoUnavailable):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    unexpected = next(entry for entry in logs if entry["event"] == "suno.unexpected_answer")
    assert unexpected["path"] == "mcp:audio-create"
    assert unexpected["error_path"] == error_path
    if clip_count is not None:
        assert unexpected["clip_count"] == clip_count


async def test_text_only_result_is_refused() -> None:
    text = json.dumps(_CREATION)
    result = ToolResult(content=[msgspec.Raw(msgspec.json.encode({"type": "text", "text": text}))])
    mcp = _FakeMcp(result)
    creator = McpSunoCreator(mcp, url="https://api.suno.com/mcp")

    with capture_logs() as logs, pytest.raises(SunoUnavailable):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    assert all("clip-a" not in repr(log) and text not in repr(log) for log in logs)


async def test_arguments_are_byte_identical_across_calls() -> None:
    creator, mcp = _creator(_CREATION)
    for _ in range(2):
        await creator.create_song(_TOKEN, _BODY, idempotency_key=_KEY)

    first, second = mcp.calls
    assert (
        json.dumps(first[2], separators=(",", ":")).encode()
        == json.dumps(second[2], separators=(",", ":")).encode()
    )
