"""Parsing and validation for configured web origins."""

from __future__ import annotations

from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}


def normalize_origin(value: str) -> str | None:
    """Return a normalized bare HTTP(S) origin, or ``None`` for anything else."""
    if not value or value != value.strip() or "*" in value:
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in _DEFAULT_PORTS
        or not parsed.netloc
        or parsed.hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or "?" in value
        or "#" in value
        or parsed.netloc.endswith(":")
        or any(char.isspace() for char in parsed.netloc)
    ):
        return None
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if ":" in host:  # retain the brackets required around an IPv6 authority
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        host = f"{host}:{port}"
    return f"{scheme}://{host}"


def normalize_allowed_origins(origins: list[str], *, debug: bool) -> list[str]:
    """Validate, normalize and deduplicate explicitly allowed browser origins."""
    normalized: list[str] = []
    seen: set[str] = set()
    for origin in origins:
        canonical = normalize_origin(origin)
        if canonical is None:
            raise ValueError(
                "MCP_ALLOWED_ORIGINS entries must be bare https origins "
                "(or localhost/127.0.0.1 http origins with DEBUG)"
            )
        parsed = urlsplit(canonical)
        if parsed.scheme == "http" and not (
            debug and parsed.hostname in {"localhost", "127.0.0.1"}
        ):
            raise ValueError(
                "MCP_ALLOWED_ORIGINS http origins are limited to localhost and 127.0.0.1 with DEBUG"
            )
        if canonical not in seen:
            normalized.append(canonical)
            seen.add(canonical)
    return normalized
