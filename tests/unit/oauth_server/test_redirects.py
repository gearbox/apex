"""C2: each redirect URI rule of D3″, and exact matching with the loopback port exception."""

from __future__ import annotations

import pytest

from src.oauth_server import (
    ErrorCode,
    OAuthError,
    RedirectKind,
    append_query,
    redirect_matches,
    validate_redirect_uri,
)


@pytest.mark.parametrize(
    ("uri", "kind"),
    [
        ("https://claude.ai/api/mcp/auth_callback", RedirectKind.WEB),
        ("https://example.com:8443/cb?x=1", RedirectKind.WEB),
        ("http://localhost:57992/callback", RedirectKind.LOOPBACK),
        ("http://127.0.0.1:6274/oauth/callback", RedirectKind.LOOPBACK),
        ("http://[::1]:8000/cb", RedirectKind.LOOPBACK),
        ("http://localhost/cb", RedirectKind.LOOPBACK),
        ("cursor://cb", RedirectKind.APP),
        ("com.example.app:/cb", RedirectKind.APP),
        ("vscode://publisher.name/auth", RedirectKind.APP),
    ],
)
def test_accepted(uri: str, kind: RedirectKind) -> None:
    assert validate_redirect_uri(uri) is kind


@pytest.mark.parametrize(
    "uri",
    [
        "http://example.com/cb",
        "http://localhost.example.com/cb",
        "http://127.0.0.1.example.com/cb",
        "http://127.1/cb",
        "http://localhost:80@example.com/cb",
        "file:///x",
        "javascript:x",
        "data:text/html,x",
        "vbscript:x",
        "about:blank",
        "blob:https://a/b",
        "filesystem:x",
        "ws://localhost/cb",
        "wss://a/b",
        "ftp://a/b",
        "https://a/b#f",
        "https://a/b#",
        "https://u@a/b",
        "https://u:p@a/b",
        "cursor://u@cb",
        "https://a.example\\@b.example/cb",
        "https:/cb",
        "https:cb",
        "HTTPS://a/b",
        "http://localhost:port/cb",
        "https://[not-an-address/cb",
        "https://a/b c",
        "https://a/b\tc",
        "https://a/b\x00c",
        "https://exämple.com/cb",
        "cursor:",
        "//a/b",
        "/relative",
        "",
    ],
)
def test_refused(uri: str) -> None:
    with pytest.raises(OAuthError) as refused:
        validate_redirect_uri(uri)

    assert refused.value.error is ErrorCode.INVALID_REDIRECT_URI


@pytest.mark.parametrize(
    ("registered", "presented"),
    [
        ("https://a.example/cb", "https://a.example/cb"),
        ("http://localhost/callback", "http://localhost:57992/callback"),
        ("http://localhost:1111/callback", "http://localhost:2222/callback"),
        ("http://127.0.0.1:6274/oauth/callback", "http://127.0.0.1:9/oauth/callback"),
        ("http://[::1]/cb", "http://[::1]:4000/cb"),
        ("http://localhost:1/cb?x=1", "http://localhost:2/cb?x=1"),
    ],
)
def test_matching(registered: str, presented: str) -> None:
    assert redirect_matches(registered, presented)


@pytest.mark.parametrize(
    ("registered", "presented"),
    [
        ("https://a.example/cb", "https://a.example:444/cb"),
        ("https://a.example/cb", "https://a.example/cb/"),
        ("https://a.example/cb", "https://a.example/cb?x=1"),
        ("https://localhost:1/cb", "https://localhost:2/cb"),
        ("http://localhost:1/cb", "http://127.0.0.1:1/cb"),
        ("http://localhost:1/cb", "http://localhost:2/other"),
        ("http://localhost:1/cb", "http://localhost:2/cb?x=1"),
        ("http://localhost:1/cb", "https://localhost:2/cb"),
        ("http://localhost:1/cb", "http://localhost:2/cb#f"),
        ("http://localhost:1/cb", "http://evil@localhost:2/cb"),
        ("cursor://cb", "cursor://cb2"),
    ],
)
def test_not_matching(registered: str, presented: str) -> None:
    assert not redirect_matches(registered, presented)


def test_append_query_keeps_an_existing_query_and_encodes_values() -> None:
    assert append_query("https://a/cb", {"state": "a b&c"}) == "https://a/cb?state=a+b%26c"
    assert append_query("https://a/cb?x=1", {"code": "y"}) == "https://a/cb?x=1&code=y"
    assert append_query("cursor://cb", {"code": "y"}) == "cursor://cb?code=y"
