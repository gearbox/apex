"""AES-256-GCM sealing of connected accounts' tokens (SL-2)."""

from __future__ import annotations

from uuid import UUID

import pytest

from src.api.services.external_accounts.crypto import (
    NONCE_BYTES,
    TokenCipher,
    TokenCipherError,
    token_aad,
)
from src.core.enums import ExternalProvider
from tests.suno_support import KEY_A, KEY_B, make_cipher

pytestmark = pytest.mark.unit

_USER = UUID(int=7)
_AAD = token_aad(ExternalProvider.SUNO, _USER, "synthara")
_SECRET = "refresh-token-9d2f"


def test_the_associated_data_is_the_row_it_belongs_to() -> None:
    assert f"suno:{_USER}:synthara".encode() == _AAD


def test_a_blob_is_nonce_plus_ciphertext_and_tag_and_holds_no_plaintext() -> None:
    blob, key_id = make_cipher().seal(_SECRET, _AAD)

    assert key_id == "a"
    assert len(blob) == NONCE_BYTES + len(_SECRET.encode()) + 16
    assert _SECRET.encode() not in blob
    assert make_cipher().open(blob, key_id, _AAD) == _SECRET


def test_every_seal_uses_a_fresh_nonce() -> None:
    cipher = make_cipher()
    first, _ = cipher.seal(_SECRET, _AAD)
    second, _ = cipher.seal(_SECRET, _AAD)

    assert first[:NONCE_BYTES] != second[:NONCE_BYTES]
    assert first[NONCE_BYTES:] != second[NONCE_BYTES:]


@pytest.mark.parametrize(
    "aad",
    [
        token_aad(ExternalProvider.SUNO, UUID(int=8), "synthara"),
        token_aad(ExternalProvider.SUNO, _USER, "vex"),
        b"",
    ],
    ids=["another-user", "another-product", "none"],
)
def test_a_blob_opens_only_for_its_own_row(aad: bytes) -> None:
    blob, key_id = make_cipher().seal(_SECRET, _AAD)

    with pytest.raises(TokenCipherError):
        make_cipher().open(blob, key_id, aad)


def test_rotation_opens_the_old_key_and_seals_with_the_active_one() -> None:
    old_blob, old_id = make_cipher("a").seal(_SECRET, _AAD)
    rotated = make_cipher("b", ring=("a", "b"))

    new_blob, new_id = rotated.seal(_SECRET, _AAD)

    assert (old_id, new_id) == ("a", "b")
    assert rotated.open(old_blob, old_id, _AAD) == _SECRET
    assert rotated.open(new_blob, new_id, _AAD) == _SECRET


def test_a_key_that_left_the_ring_or_a_wrong_one_fails_without_leaking() -> None:
    blob, key_id = make_cipher("a").seal(_SECRET, _AAD)
    other_key_under_the_same_id = TokenCipher({"a": KEY_B}, "a")

    for cipher in (make_cipher("b", ring=("b",)), other_key_under_the_same_id):
        with pytest.raises(TokenCipherError) as caught:
            cipher.open(blob, key_id, _AAD)
        assert _SECRET not in str(caught.value)
        assert caught.value.__cause__ is None


@pytest.mark.parametrize("damage", ["flip", "truncate", "empty"])
def test_a_damaged_blob_is_refused(damage: str) -> None:
    blob, key_id = make_cipher().seal(_SECRET, _AAD)
    broken = {
        "flip": blob[:-1] + bytes([blob[-1] ^ 1]),
        "truncate": blob[: NONCE_BYTES + 3],
        "empty": b"",
    }[damage]

    with pytest.raises(TokenCipherError):
        make_cipher().open(broken, key_id, _AAD)


@pytest.mark.parametrize(
    ("keys", "active"),
    [({"a": KEY_A[:16]}, "a"), ({"a": KEY_A}, "b"), ({}, "a")],
    ids=["short-key", "unknown-active", "empty"],
)
def test_an_unusable_ring_is_refused(keys: dict[str, bytes], active: str) -> None:
    with pytest.raises(ValueError, match="token"):
        TokenCipher(keys, active)
