"""The pending-request and code stores: what is written comes back, once."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from src.api.security.utils import hash_token
from src.api.services.mcp.redis_stores import (
    CODE_PREFIX,
    RedisCodeStore,
    RedisPendingAuthorizationStore,
)
from src.oauth_server import AuthorizationCode, PendingAuthorization
from tests.mcp_support import FakeStoreRedis

pytestmark = pytest.mark.unit

_AT = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
_TTL = timedelta(minutes=10)


async def test_a_pending_request_is_read_and_then_taken_once() -> None:
    redis = FakeStoreRedis()
    store = RedisPendingAuthorizationStore(lambda: redis)  # type: ignore[arg-type, return-value]
    pending = PendingAuthorization(
        request_id="r1",
        tenant="synthara",
        client_id="c1",
        redirect_uri="https://claude.ai/api/mcp/auth_callback",
        scope="studio:read",
        resource="https://api.synthara.app/mcp",
        state=None,
        code_challenge="x" * 43,
        expires_at=_AT,
    )

    await store.put(pending, ttl=_TTL)

    assert redis.ttls == {"mcp:authz:r1": _TTL}
    assert await store.get("r1") == pending
    assert await store.take("r1") == pending
    assert await store.take("r1") is None
    assert await store.get("r1") is None


async def test_a_code_is_kept_under_its_hash_and_taken_once() -> None:
    redis = FakeStoreRedis()
    store = RedisCodeStore(lambda: redis)  # type: ignore[arg-type, return-value]
    approved = AuthorizationCode(
        tenant="synthara",
        subject="u1",
        client_id="c1",
        redirect_uri="https://claude.ai/api/mcp/auth_callback",
        scope="studio:read",
        resource="https://api.synthara.app/mcp",
        code_challenge="x" * 43,
        session_issued_at=_AT,
        expires_at=_AT + timedelta(seconds=60),
    )

    await store.put("mcp_ac_secret", approved, ttl=_TTL)

    assert list(redis.data) == [f"mcp:code:{hash_token('mcp_ac_secret')}"]
    assert "mcp_ac_secret" not in repr(redis.data)
    assert await store.take("mcp_ac_secret") == approved
    assert await store.take("mcp_ac_secret") is None


async def test_a_code_with_the_previous_schema_is_invalid_grant_and_logged() -> None:
    redis = FakeStoreRedis()
    store = RedisCodeStore(lambda: redis)  # type: ignore[arg-type, return-value]
    code = "mcp_ac_old_schema"
    legacy_time_field = "approved" + "_at"
    redis.data[f"{CODE_PREFIX}{hash_token(code)}"] = json.dumps(
        {
            "tenant": "synthara",
            "subject": "u1",
            "client_id": "c1",
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "scope": "studio:read",
            "resource": "https://api.synthara.app/mcp",
            "code_challenge": "x" * 43,
            legacy_time_field: _AT.isoformat(),
            "expires_at": (_AT + timedelta(seconds=60)).isoformat(),
        }
    ).encode()

    with capture_logs() as logs:
        assert await store.take(code) is None

    assert logs[0]["event"] == "mcp.oauth.code.undecodable"
    assert code not in repr(logs)
