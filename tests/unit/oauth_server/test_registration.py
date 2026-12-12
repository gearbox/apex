"""C3 and D3″: dynamic client registration.

The three "observed" bodies below are **stand-ins** written from the redirect URIs the M1
prompt names. The M0 fixture (``mcp_m0_observed_clients.json``) was not delivered to this
repository, so nothing here is claimed to be a captured request.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from src.oauth_server import ErrorCode, OAuthError, registration_response
from src.oauth_server.registration import parse_registration
from tests.oauth_server_fakes import POLICY, make_harness

_STAND_IN_CLIENTS: dict[str, list[str]] = {
    "claude.ai": [
        "https://claude.ai/api/mcp/auth_callback",
        "https://claude.com/api/mcp/auth_callback",
    ],
    "claude-code": ["http://localhost:57992/callback"],
    "mcp-inspector": [
        "http://localhost:6274/oauth/callback",
        "http://127.0.0.1:6274/oauth/callback/debug",
    ],
}


def _body(**fields: Any) -> bytes:
    return json.dumps({"redirect_uris": ["https://a.example/cb"], **fields}).encode()


def _refused(body: bytes) -> ErrorCode:
    with pytest.raises(OAuthError) as refused:
        parse_registration(body, POLICY)
    return refused.value.error


@pytest.mark.parametrize("response_types", [None, ["code"], "omit"])
@pytest.mark.parametrize("application_type", [None, "web", "native"])
@pytest.mark.parametrize("name", sorted(_STAND_IN_CLIENTS))
async def test_observed_clients_register(
    name: str, application_type: str | None, response_types: list[str] | str | None
) -> None:
    fields: dict[str, Any] = {
        "client_name": name,
        "redirect_uris": _STAND_IN_CLIENTS[name],
        "grant_types": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_method": "none",
        "application_type": application_type,
    }
    if response_types != "omit":
        fields["response_types"] = response_types
    harness = make_harness()

    client = await harness.server.register(json.dumps(fields).encode(), tenant="synthara")

    assert list(client.redirect_uris) == _STAND_IN_CLIENTS[name]
    answer = registration_response(client)
    assert answer["token_endpoint_auth_method"] == "none"
    assert answer["response_types"] == ["code"]
    assert answer.get("application_type") == application_type
    assert "client_secret" not in answer


@pytest.mark.parametrize("method", ["client_secret_post", "client_secret_basic", "private_key_jwt"])
def test_a_confidential_client_is_refused(method: str) -> None:
    assert _refused(_body(token_endpoint_auth_method=method)) is ErrorCode.INVALID_CLIENT_METADATA


@pytest.mark.parametrize(
    "fields",
    [
        {"grant_types": ["authorization_code", "client_credentials"]},
        {"grant_types": ["implicit"]},
        {"response_types": ["token"]},
        {"response_types": ["code", "id_token"]},
        {"client_name": 7},
        {"redirect_uris": "https://a.example/cb"},
    ],
)
def test_unsupported_metadata_is_refused(fields: dict[str, Any]) -> None:
    assert _refused(_body(**fields)) is ErrorCode.INVALID_CLIENT_METADATA


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'"x"', b"\xff\xfe"])
def test_a_body_that_is_not_a_registration_object_is_refused(body: bytes) -> None:
    assert _refused(body) is ErrorCode.INVALID_CLIENT_METADATA


def test_a_deeply_nested_unknown_field_is_skipped_without_crashing() -> None:
    nested = b"[" * 100_000 + b"]" * 100_000
    body = b'{"redirect_uris": ["https://a.example/cb"], "x": ' + nested + b"}"

    try:
        registration = parse_registration(body, POLICY)
    except OAuthError as refused:
        assert refused.error is ErrorCode.INVALID_CLIENT_METADATA
    else:
        assert registration.redirect_uris == ("https://a.example/cb",)


@pytest.mark.parametrize(
    "uris",
    [
        None,
        [],
        [f"https://a.example/{n}" for n in range(6)],
        ["https://a.example/" + "x" * 500],
        ["https://a.example/cb", "http://example.com/cb"],
    ],
)
def test_redirect_uri_limits(uris: list[str] | None) -> None:
    assert _refused(_body(redirect_uris=uris)) is ErrorCode.INVALID_REDIRECT_URI


def test_five_redirect_uris_are_allowed() -> None:
    uris = [f"https://a.example/{n}" for n in range(5)]

    assert parse_registration(_body(redirect_uris=uris), POLICY).redirect_uris == tuple(uris)


def test_unknown_fields_are_ignored() -> None:
    registration = parse_registration(
        _body(logo_uri="https://a/logo.png", software_statement="x", scope="admin"), POLICY
    )

    assert registration.redirect_uris == ("https://a.example/cb",)


def test_the_client_name_loses_control_and_format_characters_and_is_cut() -> None:
    name = " Cl\x00au\nde\u202e\u200b " + "x" * 200

    registration = parse_registration(_body(client_name=name), POLICY)

    assert registration.client_name == ("Claude " + "x" * 200)[:128]


@pytest.mark.parametrize("name", ["", "   ", "\x00\x01", None])
def test_an_empty_client_name_is_absent(name: str | None) -> None:
    assert parse_registration(_body(client_name=name), POLICY).client_name is None


@pytest.mark.parametrize(
    "uri",
    [
        "javascript:alert(1)",
        "https://a.example/" + "x" * 500,
        "https://a.example/\x00",
        "not a url",
        "https://[broken",
    ],
)
def test_an_unusable_client_uri_is_dropped(uri: str) -> None:
    assert parse_registration(_body(client_uri=uri), POLICY).client_uri is None


def test_a_client_uri_is_kept() -> None:
    registration = parse_registration(_body(client_uri="https://claude.ai"), POLICY)

    assert registration.client_uri == "https://claude.ai"


def test_an_unknown_application_type_is_not_stored() -> None:
    assert parse_registration(_body(application_type="desktop"), POLICY).application_type is None


def test_omitted_types_default_to_what_the_server_supports() -> None:
    registration = parse_registration(_body(), POLICY)

    assert registration.grant_types == ("authorization_code", "refresh_token")
    assert registration.response_types == ("code",)
