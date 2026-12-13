"""MCP uses the same fail-open moving-window helper as HTTP rate limiting."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from limits.aio.storage import MemoryStorage
from redis.exceptions import RedisError
from structlog.testing import capture_logs

from src.api.middleware import rate_limit

if TYPE_CHECKING:
    import pytest


async def test_rate_limit_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenLimiter:
        def __init__(self, _storage: object) -> None:
            pass

        async def hit(self, *_args: Any) -> bool:
            raise RedisError("test storage failure")

    monkeypatch.setattr(rate_limit, "MovingWindowRateLimiter", BrokenLimiter)
    monkeypatch.setattr(rate_limit, "_limiter_storage", MemoryStorage())
    with capture_logs() as logs:
        outcome = await rate_limit.hit_rate_limit(
            "rate_limit:mcp_tool:grant", rate_limit.parse_rate_limit("2/minute")
        )

    assert outcome.allowed is True
    assert outcome.retry_after is None
    assert any(log["event"] == "rate_limit.storage_error" for log in logs)


async def test_a_grant_shares_one_moving_window_across_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rate_limit, "_limiter_storage", MemoryStorage())
    limit = rate_limit.parse_rate_limit("1/minute")

    first = await rate_limit.hit_rate_limit("rate_limit:mcp_tool:grant", limit)
    second = await rate_limit.hit_rate_limit("rate_limit:mcp_tool:grant", limit)
    other_grant = await rate_limit.hit_rate_limit("rate_limit:mcp_tool:other", limit)

    assert first.allowed is True
    assert second.allowed is False
    assert second.retry_after is not None
    assert other_grant.allowed is True
