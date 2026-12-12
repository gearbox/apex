"""PKCE with the ``S256`` method only (RFC 7636). Pure: no I/O."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from typing import Final

# RFC 7636 §4.1 and §4.2: 43 to 128 unreserved characters.
_PKCE_VALUE: Final = re.compile(r"[A-Za-z0-9\-._~]{43,128}")


def is_challenge(value: str) -> bool:
    """Whether a ``code_challenge`` has the allowed shape.

    Args:
        value: The challenge of an authorization request.
    """
    return _PKCE_VALUE.fullmatch(value) is not None


def verify_s256(verifier: str, challenge: str) -> bool:
    """Whether a ``code_verifier`` proves possession of an ``S256`` challenge.

    Args:
        verifier: The secret presented at the token endpoint.
        challenge: The challenge stored with the authorization code.

    Returns:
        False for a verifier of the wrong shape or the wrong value.
    """
    if not _PKCE_VALUE.fullmatch(verifier):
        return False
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return hmac.compare_digest(digest.rstrip(b"="), challenge.encode())
