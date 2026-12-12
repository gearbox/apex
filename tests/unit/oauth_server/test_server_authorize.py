"""C4: the authorization request and the user's decision."""

from __future__ import annotations

from datetime import timedelta

import pytest

from src.oauth_server import AuthorizeError, ErrorCode
from tests.oauth_server_fakes import (
    CHALLENGE,
    CLAUDE_CALLBACK,
    ISSUER,
    OTHER_TENANT,
    RESOURCE,
    STATE,
    SUBJECT,
    TENANT,
    Harness,
    make_harness,
    query_of,
)


async def _refusal(harness: Harness, params: dict[str, str]) -> AuthorizeError:
    with pytest.raises(AuthorizeError) as refused:
        await harness.server.begin_authorization(params, tenant=TENANT, resource=RESOURCE)
    assert harness.pending.by_id == {}
    return refused.value


@pytest.mark.parametrize("client_id", [None, "", "mcpc_unknown"])
async def test_an_unknown_client_is_never_redirected(client_id: str | None) -> None:
    harness = make_harness()
    await harness.register()

    error = await _refusal(harness, harness.authorize_params("x", client_id=client_id))

    assert (error.error, error.redirect_uri) == (ErrorCode.INVALID_CLIENT, None)


async def test_a_client_of_another_tenant_is_unknown() -> None:
    harness = make_harness()
    client = await harness.register(tenant=OTHER_TENANT)

    error = await _refusal(harness, harness.authorize_params(client.client_id))

    assert (error.error, error.redirect_uri) == (ErrorCode.INVALID_CLIENT, None)


@pytest.mark.parametrize(
    "redirect_uri",
    [None, "", "https://evil.example/cb", CLAUDE_CALLBACK + "/", "https://claude.ai/"],
)
async def test_no_error_reaches_an_unvalidated_redirect_uri(redirect_uri: str | None) -> None:
    harness = make_harness()
    client = await harness.register()
    # Everything else is wrong too: the redirect URI is judged first.
    params = harness.authorize_params(
        client.client_id,
        redirect_uri=redirect_uri,
        response_type="token",
        code_challenge=None,
        resource=None,
        scope="admin",
    )

    error = await _refusal(harness, params)

    assert (error.error, error.redirect_uri) == (ErrorCode.INVALID_REDIRECT_URI, None)


async def test_a_loopback_port_change_matches_and_is_kept() -> None:
    harness = make_harness()
    client = await harness.register("http://localhost:1111/callback")

    pending = await harness.server.begin_authorization(
        harness.authorize_params(client.client_id, redirect_uri="http://localhost:57992/callback"),
        tenant=TENANT,
        resource=RESOURCE,
    )

    assert pending.redirect_uri == "http://localhost:57992/callback"


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"response_type": "token"}, ErrorCode.UNSUPPORTED_RESPONSE_TYPE),
        ({"response_type": None}, ErrorCode.UNSUPPORTED_RESPONSE_TYPE),
        ({"code_challenge": None}, ErrorCode.INVALID_REQUEST),
        ({"code_challenge": "short"}, ErrorCode.INVALID_REQUEST),
        ({"code_challenge": "a" * 129}, ErrorCode.INVALID_REQUEST),
        ({"code_challenge_method": "plain"}, ErrorCode.INVALID_REQUEST),
        ({"code_challenge_method": None}, ErrorCode.INVALID_REQUEST),
        ({"resource": None}, ErrorCode.INVALID_TARGET),
        ({"resource": RESOURCE + "/"}, ErrorCode.INVALID_TARGET),
        ({"resource": ISSUER}, ErrorCode.INVALID_TARGET),
        ({"scope": "studio:read admin"}, ErrorCode.INVALID_SCOPE),
        # The documented order, with several faults at once.
        ({"response_type": "x", "resource": "x"}, ErrorCode.UNSUPPORTED_RESPONSE_TYPE),
        ({"code_challenge": None, "resource": "x"}, ErrorCode.INVALID_REQUEST),
        ({"resource": "x", "scope": "admin"}, ErrorCode.INVALID_TARGET),
    ],
)
async def test_after_validation_errors_go_to_the_client(
    changes: dict[str, str | None], expected: ErrorCode
) -> None:
    harness = make_harness()
    client = await harness.register()

    error = await _refusal(harness, harness.authorize_params(client.client_id, **changes))

    assert error.error is expected
    assert (error.redirect_uri, error.state) == (CLAUDE_CALLBACK, STATE)


@pytest.mark.parametrize("scope", [None, "", "studio:read", "studio:read studio:read"])
async def test_the_pending_request_holds_what_was_validated(scope: str | None) -> None:
    harness = make_harness()
    client = await harness.register()

    pending = await harness.server.begin_authorization(
        harness.authorize_params(client.client_id, scope=scope), tenant=TENANT, resource=RESOURCE
    )

    assert pending.scope == "studio:read"
    assert (pending.tenant, pending.client_id, pending.resource) == (
        TENANT,
        client.client_id,
        RESOURCE,
    )
    assert (pending.state, pending.code_challenge) == (STATE, CHALLENGE)
    assert pending.expires_at == harness.clock.now() + timedelta(minutes=10)
    assert await harness.server.describe(pending.request_id, tenant=TENANT) == pending


async def _pending_id(harness: Harness, **changes: str | None) -> str:
    client = await harness.register()
    pending = await harness.server.begin_authorization(
        harness.authorize_params(client.client_id, **changes), tenant=TENANT, resource=RESOURCE
    )
    return pending.request_id


async def test_approval_returns_code_state_and_issuer_once() -> None:
    harness = make_harness()
    request_id = await _pending_id(harness)

    url = await harness.server.decide(
        request_id,
        tenant=TENANT,
        subject=SUBJECT,
        approve=True,
        issuer=ISSUER,
        session_issued_at=harness.clock.now(),
    )
    second = await harness.server.decide(
        request_id,
        tenant=TENANT,
        subject=SUBJECT,
        approve=True,
        issuer=ISSUER,
        session_issued_at=harness.clock.now(),
    )

    assert url is not None
    assert url.startswith(CLAUDE_CALLBACK + "?")
    query = query_of(url)
    assert set(query) == {"code", "state", "iss"}
    assert (query["state"], query["iss"]) == (STATE, ISSUER)
    assert harness.codes.by_code[query["code"]].subject == SUBJECT
    assert second is None


async def test_denial_returns_access_denied_and_no_code() -> None:
    harness = make_harness()
    request_id = await _pending_id(harness)

    url = await harness.server.decide(
        request_id,
        tenant=TENANT,
        subject=SUBJECT,
        approve=False,
        issuer=ISSUER,
        session_issued_at=harness.clock.now(),
    )

    assert url is not None
    assert query_of(url) == {"error": "access_denied", "state": STATE, "iss": ISSUER}
    assert harness.codes.by_code == {}


async def test_a_request_without_state_gets_none_back() -> None:
    harness = make_harness()
    request_id = await _pending_id(harness, state=None)

    url = await harness.server.decide(
        request_id,
        tenant=TENANT,
        subject=SUBJECT,
        approve=False,
        issuer=ISSUER,
        session_issued_at=harness.clock.now(),
    )

    assert url is not None
    assert set(query_of(url)) == {"error", "iss"}


async def test_another_tenant_can_neither_see_nor_spend_a_request() -> None:
    harness = make_harness()
    request_id = await _pending_id(harness)

    assert await harness.server.describe(request_id, tenant=OTHER_TENANT) is None
    assert (
        await harness.server.decide(
            request_id,
            tenant=OTHER_TENANT,
            subject=SUBJECT,
            approve=True,
            issuer=ISSUER,
            session_issued_at=harness.clock.now(),
        )
        is None
    )
    assert await harness.server.describe(request_id, tenant=TENANT) is not None


async def test_an_expired_request_is_gone() -> None:
    harness = make_harness()
    request_id = await _pending_id(harness)

    harness.clock.advance(timedelta(minutes=10))

    assert await harness.server.describe(request_id, tenant=TENANT) is None
    assert (
        await harness.server.decide(
            request_id,
            tenant=TENANT,
            subject=SUBJECT,
            approve=True,
            issuer=ISSUER,
            session_issued_at=harness.clock.now(),
        )
        is None
    )
