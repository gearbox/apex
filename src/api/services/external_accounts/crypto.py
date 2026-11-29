"""AES-256-GCM encryption of the tokens of connected accounts, with a key ring (SL-2).

A blob is ``nonce(12) || ciphertext+tag``. Writes use the active key; a read uses whichever key of
the ring the row names, so a key is rotated by adding the new one, making it active and keeping the
old one until every row has been rewritten (a refresh rewrites a row with the active key).

The associated data binds a blob to the row it was written for: copied to another user's row, it
does not decrypt. Nothing here logs, and no error carries a plaintext, a key or a blob.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Final

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    from src.core.enums import ExternalProvider

__all__ = ["NONCE_BYTES", "TokenCipher", "TokenCipherError", "token_aad"]

NONCE_BYTES: Final = 12
_KEY_BYTES: Final = 32


class TokenCipherError(Exception):
    """A stored token cannot be decrypted: an unknown key id, or a blob that was not written for
    this row with that key. A deployment or data fault, never the client's."""


def token_aad(provider: ExternalProvider, user_id: UUID, product_id: str) -> bytes:
    """The associated data of a link's tokens: ``"{provider}:{user_id}:{product_id}"``."""
    return f"{provider.value}:{user_id}:{product_id}".encode()


class TokenCipher:
    """Seals with the active key of a ring; opens with the key a blob names."""

    def __init__(self, keys: Mapping[str, bytes], active: str) -> None:
        """Args:
        keys: Key id -> 32 key bytes (``EXTERNAL_TOKEN_KEYS``).
        active: The id new writes use (``EXTERNAL_TOKEN_ACTIVE_KEY``).

        Raises:
            ValueError: A key is not 32 bytes, or ``active`` is not in the ring.
        """
        if any(len(key) != _KEY_BYTES for key in keys.values()):
            raise ValueError("every token key must be 32 bytes")
        if active not in keys:
            raise ValueError("the active token key is not in the ring")
        self._ciphers = {key_id: AESGCM(key) for key_id, key in keys.items()}
        self._active = active

    def seal(self, plaintext: str, aad: bytes) -> tuple[bytes, str]:
        """``(blob, key_id)`` with a fresh random nonce."""
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._ciphers[self._active].encrypt(nonce, plaintext.encode(), aad)
        return nonce + sealed, self._active

    def open(self, blob: bytes, key_id: str, aad: bytes) -> str:
        """The plaintext of ``blob``.

        Raises:
            TokenCipherError: ``key_id`` is not in the ring, or the blob does not authenticate
                with it and ``aad``.
        """
        cipher = self._ciphers.get(key_id)
        if cipher is None:
            raise TokenCipherError("unknown token key id")
        try:
            plaintext = cipher.decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], aad)
        except (InvalidTag, ValueError):
            raise TokenCipherError("a stored token does not decrypt") from None
        return plaintext.decode()
