"""C5: PKCE S256 (RFC 7636), with the appendix B vector."""

from __future__ import annotations

import pytest

from src.oauth_server.pkce import is_challenge, verify_s256

_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_the_rfc_vector_verifies() -> None:
    assert verify_s256(_VERIFIER, _CHALLENGE)


@pytest.mark.parametrize(
    "verifier",
    [
        _VERIFIER[:-1] + "l",
        _VERIFIER[:42],
        "a" * 129,
        _VERIFIER + " ",
        _VERIFIER[:-1] + "é",
        "",
    ],
)
def test_wrong_or_misshapen_verifiers_fail(verifier: str) -> None:
    assert not verify_s256(verifier, _CHALLENGE)


def test_a_short_verifier_fails_even_against_its_own_hash() -> None:
    import base64
    import hashlib

    short = "a" * 42
    challenge = base64.urlsafe_b64encode(hashlib.sha256(short.encode()).digest()).rstrip(b"=")

    assert not verify_s256(short, challenge.decode())


@pytest.mark.parametrize(
    ("value", "allowed"),
    [
        ("a" * 43, True),
        ("a" * 128, True),
        ("a" * 42, False),
        ("a" * 129, False),
        ("a" * 42 + "=", False),
    ],
)
def test_challenge_shape(value: str, allowed: bool) -> None:
    assert is_challenge(value) is allowed
