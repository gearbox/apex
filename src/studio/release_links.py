"""Pure validation helpers for a track release's label, URL, and destination rules."""

from __future__ import annotations

from urllib.parse import urlsplit

from src.core.enums import StudioReleaseDestination
from src.studio.constraints import RELEASE_URL_MAX
from src.studio.errors import ReleaseInvalid, ReleaseUrlInvalid

__all__ = ["normalize_release_url", "validate_release_fields"]

_BIDI_CONTROLS = frozenset(
    {
        "\u200e",
        "\u200f",
        *map(chr, range(0x202A, 0x202F)),
        *map(chr, range(0x2066, 0x206A)),
    }
)


def normalize_release_url(raw: str) -> str:
    """Validate an HTTPS release URL without rewriting its path or query string.

    Userinfo and fragments are refused so a link is safe to share in an assistant-visible
    catalog. Hosts are deliberately not destination-specific: short links and artist-owned
    domains are valid destinations too.
    """
    if any(
        ord(character) < 0x20
        or ord(character) == 0x7F
        or character.isspace()
        or character in _BIDI_CONTROLS
        for character in raw
    ):
        raise ReleaseUrlInvalid
    value = raw
    if not value or len(value) > RELEASE_URL_MAX or "#" in value:
        raise ReleaseUrlInvalid
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        # Accessing port validates malformed/non-numeric ports as well as the hostname parser.
        _ = parsed.port
    except ValueError as exc:
        raise ReleaseUrlInvalid from exc
    if (
        parsed.scheme.lower() != "https"
        or hostname is None
        or not hostname
        or "@" in parsed.netloc
        or any(character.isspace() for character in parsed.netloc)
    ):
        raise ReleaseUrlInvalid
    return value


def validate_release_fields(
    destination: StudioReleaseDestination, label: str | None, url: str | None
) -> tuple[str | None, str | None]:
    """Normalize the label and URL, then enforce the destination's cross-field rules."""
    clean_label = None if label is None else label.strip()
    clean_url = None if url is None else normalize_release_url(url)

    if clean_label is not None and len(clean_label) < 1:
        raise ReleaseInvalid("label")
    if (
        destination in (StudioReleaseDestination.OTHER, StudioReleaseDestination.OFFLINE)
        and clean_label is None
    ):
        raise ReleaseInvalid("label")
    if destination is StudioReleaseDestination.OFFLINE:
        if clean_url is not None:
            raise ReleaseInvalid("url")
    elif clean_url is None:
        raise ReleaseInvalid("url")
    return clean_label, clean_url
