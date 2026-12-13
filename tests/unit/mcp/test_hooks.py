"""MCP tool completion events record metadata but never arguments or result text."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from litestar_mcp.mcp.executor import MCPToolErrorResult
from structlog.testing import capture_logs

from src.api.mcp.hooks import log_tool_call
from src.api.mcp.principal import PRINCIPAL_STATE_KEY, McpPrincipal


async def test_tool_completion_log_contains_counts_and_no_user_text() -> None:
    principal = McpPrincipal(
        user_id=uuid4(),
        product_id="synthara",
        client_id="mcpc_test",
        grant_id=uuid4(),
        scopes=("studio:read",),
    )
    request = SimpleNamespace(state={PRINCIPAL_STATE_KEY: principal})
    with capture_logs() as logs:
        await log_tool_call(
            "search_studio",
            {"query": "private unique search phrase"},
            request,  # type: ignore[arg-type]
            result={"hits": [{"title": "private lyric text"}]},
            exception=None,
            duration=0.125,
        )

    (event,) = [log for log in logs if log["event"] == "mcp.tool.completed"]
    assert event["tool"] == "search_studio"
    assert event["user_id"] == str(principal.user_id)
    assert event["grant_id"] == str(principal.grant_id)
    assert event["client_id"] == principal.client_id
    assert event["duration_ms"] == 125
    assert event["result_count"] == 1
    assert "private unique search phrase" not in repr(logs)
    assert "private lyric text" not in repr(logs)


async def test_refusal_logs_only_the_error_code() -> None:
    request = SimpleNamespace(state={})
    exception = MCPToolErrorResult(
        {"error": "not_found", "message": "private title", "status_code": 404},
        status_code=404,
    )
    with capture_logs() as logs:
        await log_tool_call(
            "get_track",
            {"track_id": "private-id"},
            request,  # type: ignore[arg-type]
            result=None,
            exception=exception,
            duration=0.01,
        )

    (event,) = [log for log in logs if log["event"] == "mcp.tool.completed"]
    assert event["outcome"] == "error"
    assert event["error"] == "not_found"
    assert event["result_count"] is None
    assert "private-id" not in repr(logs)
    assert "private title" not in repr(logs)
