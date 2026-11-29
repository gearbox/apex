"""A comma-separated allow-list of host-name suffixes: the one parser of the setting and its check.

A suffix matches on a label boundary: ``example.com`` admits ``example.com`` and
``cdn.example.com``, never ``evilexample.com``.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["host_matches_suffixes", "is_host_suffix", "parse_host_suffixes"]

# Two labels at least: a single label (``com``) would admit almost any public host.
_HOST_SUFFIX: Final = re.compile(
    r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
)


def parse_host_suffixes(raw: str) -> tuple[str, ...]:
    """The entries of ``raw``, lower-cased, without a leading or trailing dot; blanks ignored."""
    return tuple(
        suffix for suffix in (part.strip().strip(".").lower() for part in raw.split(",")) if suffix
    )


def host_matches_suffixes(host: str, suffixes: tuple[str, ...]) -> bool:
    """Whether the (lower-case, no trailing dot) ``host`` is one of ``suffixes`` or a subdomain of
    one: a match on a label boundary only."""
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)


def is_host_suffix(suffix: str) -> bool:
    """Whether a parsed entry is a host name of at least two labels (no scheme, port or path),
    and not an IP address."""
    if _HOST_SUFFIX.fullmatch(suffix) is None:
        return False
    return not suffix.rsplit(".", 1)[-1].isdigit()
