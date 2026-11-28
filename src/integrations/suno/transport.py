"""The HTTP clients the Suno adapter uses, configured so nothing travels between users.

One process serves many users through the same connection pool, so a client must never keep what one
user's answer set. Cookies are therefore refused altogether, and redirects are never followed: a
``Location`` must not receive the ``Authorization`` header, and the download fetcher checks every
hop itself.
"""

from __future__ import annotations

from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx

__all__ = ["build_suno_http_client"]


def build_suno_http_client(
    *,
    timeout_s: float,
    base_url: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """A client with no cookies, no default credentials and no redirect following.

    Args:
        timeout_s: Per-operation timeout (connect, read, write, pool).
        base_url: The API base (``https://api.suno.com/v0``); absolute request URLs ignore it.
        transport: Test transport.
    """
    return httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(timeout_s),
        follow_redirects=False,
        # No domain is allowed, so no response can store a cookie for a later request to send.
        cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        transport=transport,
    )
