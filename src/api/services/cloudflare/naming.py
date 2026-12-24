"""Names of per-session GPU tunnels shared by the creator and orphan sweep."""

from __future__ import annotations


def session_tunnel_prefix(environment: str) -> str:
    """Return the tunnel name prefix owned by one environment.

    The environment comes first so no environment's prefix, nor the former ``gpu-session-``,
    is a prefix of another environment's tunnel names. Environments can share a Cloudflare
    account, so the orphan sweep must not delete tunnels it cannot see in its own database.
    """
    return f"{environment}-gpu-session-"


def session_hostname(session_id_short: str, tunnel_domain: str) -> str:
    """Return the public hostname used for a session's tunnel DNS record."""
    return f"gpu-{session_id_short}.{tunnel_domain}"


def tunnel_dns_target(tunnel_id: str) -> str:
    """Return the CNAME content that routes a hostname to a tunnel."""
    return f"{tunnel_id}.cfargotunnel.com"
