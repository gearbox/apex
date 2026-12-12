"""C5, C6 and the refresh, revocation and verification rules, over in-memory ports."""

from __future__ import annotations

from datetime import timedelta

import pytest

from src.oauth_server import ErrorCode, OAuthError, RefreshReused, authorization_server_metadata
from src.oauth_server.metadata import protected_resource_metadata
from tests.oauth_server_fakes import (
    CLAUDE_CALLBACK,
    ISSUER,
    OTHER_TENANT,
    POLICY,
    RESOURCE,
    SUBJECT,
    TENANT,
    VERIFIER,
    Harness,
    make_harness,
)


async def _refused(harness: Harness, form: dict[str, str], *, tenant: str = TENANT) -> OAuthError:
    with pytest.raises(OAuthError) as refused:
        await harness.exchange(form, tenant=tenant)
    return refused.value


async def _approved(harness: Harness) -> tuple[str, str]:
    client = await harness.register()
    return client.client_id, await harness.approve(client.client_id)


# -- the authorization code ---------------------------------------------


async def test_a_code_buys_tokens_and_only_digests_are_stored() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)

    tokens = await harness.exchange(harness.code_form(client_id, code))

    assert tokens.access_token.startswith("mcp_at_")
    assert tokens.refresh_token.startswith("mcp_rt_")
    assert (tokens.expires_in, tokens.scope) == (3600, "studio:read")
    assert tokens.body() == {
        "access_token": tokens.access_token,
        "token_type": "Bearer",
        "expires_in": 3600,
        "refresh_token": tokens.refresh_token,
        "scope": "studio:read",
    }
    assert tokens.access_token not in harness.grants.tokens
    assert tokens.refresh_token not in harness.grants.tokens
    assert len(harness.grants.tokens) == 2


async def test_a_code_is_single_use() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)
    await harness.exchange(harness.code_form(client_id, code))

    error = await _refused(harness, harness.code_form(client_id, code))

    assert error.error is ErrorCode.INVALID_GRANT
    assert len(harness.grants.grants) == 1


async def test_an_expired_code_is_refused() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)
    harness.clock.advance(timedelta(seconds=60))

    error = await _refused(harness, harness.code_form(client_id, code))

    assert error.error is ErrorCode.INVALID_GRANT


@pytest.mark.parametrize(
    "changes",
    [
        {"redirect_uri": "https://claude.com/api/mcp/auth_callback"},
        {"redirect_uri": CLAUDE_CALLBACK + "/"},
        {"code_verifier": VERIFIER[:-1] + "l"},
        {"code_verifier": VERIFIER[:42]},
        {"code": "mcp_ac_unknown"},
    ],
)
async def test_a_code_exchange_that_does_not_fit_is_refused(changes: dict[str, str]) -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)

    error = await _refused(harness, harness.code_form(client_id, code, **changes))

    assert error.error is ErrorCode.INVALID_GRANT
    assert harness.grants.grants == {}


async def test_another_client_cannot_use_a_code() -> None:
    harness = make_harness()
    _, code = await _approved(harness)
    other = await harness.register()

    error = await _refused(harness, harness.code_form(other.client_id, code))

    assert error.error is ErrorCode.INVALID_GRANT


async def test_another_resource_is_an_invalid_target() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)

    error = await _refused(
        harness, harness.code_form(client_id, code, resource="https://other.example/mcp")
    )

    assert error.error is ErrorCode.INVALID_TARGET


async def test_the_resource_may_be_left_out() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)

    tokens = await harness.exchange(harness.code_form(client_id, code, resource=None))

    assert await harness.server.authenticate(tokens.access_token, tenant=TENANT, resource=RESOURCE)


async def test_an_unknown_client_is_401() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)

    error = await _refused(harness, harness.code_form("mcpc_unknown", code))

    assert (error.error, error.status) == (ErrorCode.INVALID_CLIENT, 401)
    assert await harness.exchange(harness.code_form(client_id, code)), "the code was not spent"


async def test_a_code_of_one_tenant_is_worthless_at_another() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)

    error = await _refused(harness, harness.code_form(client_id, code), tenant=OTHER_TENANT)

    assert error.error is ErrorCode.INVALID_CLIENT


@pytest.mark.parametrize(
    "missing", ["grant_type", "client_id", "code", "redirect_uri", "code_verifier"]
)
async def test_a_missing_parameter_is_an_invalid_request(missing: str) -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)

    error = await _refused(harness, harness.code_form(client_id, code, **{missing: None}))

    assert (error.error, error.status) == (ErrorCode.INVALID_REQUEST, 400)


async def test_an_unknown_grant_type_is_refused() -> None:
    harness = make_harness()

    error = await _refused(harness, {"grant_type": "client_credentials"})

    assert error.error is ErrorCode.UNSUPPORTED_GRANT_TYPE


async def test_a_subject_that_may_no_longer_be_granted_gets_nothing() -> None:
    harness = make_harness()
    client_id, code = await _approved(harness)
    harness.grants.refused_subjects.add(SUBJECT)

    error = await _refused(harness, harness.code_form(client_id, code))

    assert error.error is ErrorCode.INVALID_GRANT
    assert harness.grants.tokens == {}


async def test_a_new_approval_supersedes_the_old_grant() -> None:
    harness = make_harness()
    client, first = await harness.connect()
    code = await harness.approve(client.client_id)

    second = await harness.exchange(harness.code_form(client.client_id, code))

    assert (
        await harness.server.authenticate(first.access_token, tenant=TENANT, resource=RESOURCE)
        is None
    )
    assert await harness.server.authenticate(second.access_token, tenant=TENANT, resource=RESOURCE)


# -- refresh ------------------------------------------------------------


async def test_a_refresh_rotates_both_tokens_and_moves_the_grant_expiry() -> None:
    harness = make_harness()
    client, first = await harness.connect()
    harness.clock.advance(timedelta(days=2))

    second = await harness.exchange(harness.refresh_form(client.client_id, first.refresh_token))

    assert second.refresh_token != first.refresh_token
    assert second.access_token != first.access_token
    assert second.grant_id == first.grant_id
    assert harness.grants.grants[first.grant_id].refresh_expires_at == (
        harness.clock.now() + timedelta(days=30)
    )


async def test_reusing_a_rotated_refresh_token_revokes_the_grant() -> None:
    harness = make_harness()
    client, first = await harness.connect()
    second = await harness.exchange(harness.refresh_form(client.client_id, first.refresh_token))

    with pytest.raises(RefreshReused) as reused:
        await harness.exchange(harness.refresh_form(client.client_id, first.refresh_token))

    assert reused.value.error is ErrorCode.INVALID_GRANT
    assert reused.value.grant_id == first.grant_id
    assert harness.grants.grants[first.grant_id].revoked_reason == "refresh_reuse"
    assert (
        await harness.server.authenticate(second.access_token, tenant=TENANT, resource=RESOURCE)
        is None
    )
    error = await _refused(harness, harness.refresh_form(client.client_id, second.refresh_token))
    assert error.error is ErrorCode.INVALID_GRANT


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"resource": "https://other.example/mcp"}, ErrorCode.INVALID_GRANT),
        ({"scope": "admin"}, ErrorCode.INVALID_SCOPE),
    ],
)
async def test_a_refused_refresh_does_not_spend_the_token(
    changes: dict[str, str], expected: ErrorCode
) -> None:
    harness = make_harness()
    client, first = await harness.connect()

    error = await _refused(
        harness, harness.refresh_form(client.client_id, first.refresh_token, **changes)
    )

    assert error.error is expected
    assert await harness.exchange(harness.refresh_form(client.client_id, first.refresh_token))


async def test_another_client_cannot_refresh_and_does_not_spend_the_token() -> None:
    harness = make_harness()
    client, first = await harness.connect()
    other = await harness.register()

    error = await _refused(harness, harness.refresh_form(other.client_id, first.refresh_token))

    assert error.error is ErrorCode.INVALID_GRANT
    assert await harness.exchange(harness.refresh_form(client.client_id, first.refresh_token))


async def test_an_expired_refresh_token_is_refused() -> None:
    harness = make_harness()
    client, first = await harness.connect()
    harness.clock.advance(timedelta(days=30))

    error = await _refused(harness, harness.refresh_form(client.client_id, first.refresh_token))

    assert error.error is ErrorCode.INVALID_GRANT


async def test_an_access_token_is_not_a_refresh_token_and_vice_versa() -> None:
    harness = make_harness()
    client, tokens = await harness.connect()

    error = await _refused(harness, harness.refresh_form(client.client_id, tokens.access_token))

    assert error.error is ErrorCode.INVALID_GRANT
    assert (
        await harness.server.authenticate(tokens.refresh_token, tenant=TENANT, resource=RESOURCE)
        is None
    )


# -- verification -------------------------------------------------------


async def test_authentication() -> None:
    harness = make_harness()
    client, tokens = await harness.connect()
    server = harness.server

    context = await server.authenticate(tokens.access_token, tenant=TENANT, resource=RESOURCE)

    assert context is not None
    assert (context.subject, context.client_id, context.scope) == (
        SUBJECT,
        client.client_id,
        "studio:read",
    )
    assert await server.authenticate("nope", tenant=TENANT, resource=RESOURCE) is None
    assert (
        await server.authenticate(tokens.access_token, tenant=OTHER_TENANT, resource=RESOURCE)
        is None
    )
    assert (
        await server.authenticate(
            tokens.access_token, tenant=TENANT, resource="https://other.example/mcp"
        )
        is None
    )
    harness.clock.advance(timedelta(hours=1))
    assert await server.authenticate(tokens.access_token, tenant=TENANT, resource=RESOURCE) is None


# -- revocation ---------------------------------------------------------


@pytest.mark.parametrize("which", ["access_token", "refresh_token"])
async def test_revoking_either_token_ends_the_grant(which: str) -> None:
    harness = make_harness()
    client, tokens = await harness.connect()

    await harness.server.revoke(
        {"token": getattr(tokens, which), "client_id": client.client_id}, tenant=TENANT
    )

    assert harness.grants.grants[tokens.grant_id].revoked_reason == "client_revoked"


@pytest.mark.parametrize(
    "form",
    [{"token": "unknown"}, {"token": "ACCESS", "client_id": "mcpc_someone_else"}],
)
async def test_a_revocation_that_does_not_apply_says_nothing_and_does_nothing(
    form: dict[str, str],
) -> None:
    harness = make_harness()
    _, tokens = await harness.connect()
    if form["token"] == "ACCESS":
        form = {**form, "token": tokens.access_token}

    await harness.server.revoke(form, tenant=TENANT)

    assert harness.grants.grants[tokens.grant_id].revoked_reason is None


async def test_revocation_is_per_tenant() -> None:
    harness = make_harness()
    _, tokens = await harness.connect()

    await harness.server.revoke({"token": tokens.access_token}, tenant=OTHER_TENANT)

    assert harness.grants.grants[tokens.grant_id].revoked_reason is None


async def test_revocation_without_a_token_is_an_invalid_request() -> None:
    harness = make_harness()

    with pytest.raises(OAuthError) as refused:
        await harness.server.revoke({}, tenant=TENANT)

    assert refused.value.error is ErrorCode.INVALID_REQUEST


# -- discovery ----------------------------------------------------------


def test_the_metadata_documents() -> None:
    server = authorization_server_metadata(ISSUER, POLICY)

    assert server["issuer"] == ISSUER
    assert server["authorization_endpoint"] == f"{ISSUER}/oauth/authorize"
    assert server["token_endpoint"] == f"{ISSUER}/oauth/token"
    assert server["registration_endpoint"] == f"{ISSUER}/oauth/register"
    assert server["revocation_endpoint"] == f"{ISSUER}/oauth/revoke"
    assert server["response_types_supported"] == ["code"]
    assert server["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    assert server["revocation_endpoint_auth_methods_supported"] == ["none"]
    assert server["scopes_supported"] == ["studio:read"]
    assert server["authorization_response_iss_parameter_supported"] is True
    assert "client_id_metadata_document_supported" not in server
    assert protected_resource_metadata(RESOURCE, ISSUER, POLICY) == {
        "resource": RESOURCE,
        "authorization_servers": [ISSUER],
        "scopes_supported": ["studio:read"],
        "bearer_methods_supported": ["header"],
        "resource_name": "Synthara",
    }
