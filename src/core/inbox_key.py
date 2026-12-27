"""The key of the inbox behind an email address, so one inbox is recognized under its aliases."""

from __future__ import annotations

import hashlib
from typing import Final

_GMAIL_DOMAINS: Final = frozenset({"gmail.com", "googlemail.com"})


def inbox_key(email: str) -> str:
    """Return a stable digest of the inbox ``email`` delivers to.

    Drops the case and a ``+tag``; Gmail also ignores dots and serves two domains. The result is
    a SHA-256 hex digest: enough to compare, and no second copy of the address in clear text. It is
    still personal data, so a row that holds it must go when the user does.

    Args:
        email: A syntactically valid address.

    Returns:
        64 lowercase hex characters.

    Raises:
        ValueError: ``email`` has no local part or no domain.
    """
    local, _, domain = email.strip().lower().rpartition("@")
    # A leading "+" is part of the mailbox name, not a tag.
    mailbox = local[:1] + local[1:].partition("+")[0]
    if domain in _GMAIL_DOMAINS:
        domain = "gmail.com"
        mailbox = mailbox.replace(".", "")
    if not mailbox or not domain:
        raise ValueError("not an email address")
    return hashlib.sha256(f"{mailbox}@{domain}".encode()).hexdigest()
