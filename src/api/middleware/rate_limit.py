"""Rate limiting middleware.

Uses the `limits` library for sliding-window counters backed by Redis
(or in-memory when Redis is not configured). Uses the async storage/strategy
variants (`limits.aio`) — under Redis, `hit()`/`get_window_stats()` are
network round-trips and must not block the event loop.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import structlog
from limits import RateLimitItem, parse
from limits.aio.storage import MemoryStorage, RedisStorage, Storage
from limits.aio.strategies import MovingWindowRateLimiter
from litestar import Request, Response
from litestar.enums import ScopeType
from litestar.middleware import MiddlewareProtocol
from litestar.status_codes import HTTP_429_TOO_MANY_REQUESTS
from redis.exceptions import RedisError

from src.api.schemas.errors import ErrorEnvelope
from src.core.config import Settings, get_settings
from src.core.product import OAuthProvider
from src.oauth_server import (
    AUTHORIZATION_PATH,
    REGISTRATION_PATH,
    REVOCATION_PATH,
    TOKEN_PATH,
)

if TYPE_CHECKING:
    from litestar.types import ASGIApp, Message, Receive, Scope, Send

logger = structlog.get_logger(__name__)

# Global storage instance
_limiter_storage: Storage | None = None


def create_storage(
    redis_url: str | None,
    *,
    socket_connect_timeout: float = 0.25,
    socket_timeout: float = 0.05,
    health_check_interval: float = 30.0,
) -> Storage:
    """Create limits storage backend.

    Args:
        redis_url: Redis connection string, or None for in-memory.
        socket_connect_timeout: Forwarded to the underlying redis client.
            Should match `Settings.redis_socket_connect_timeout_seconds` —
            this is a second, independent Redis client from the shared pool
            in src/core/redis.py, and without an explicit bound it has no
            timeout at all, stalling auth requests until the OS-level TCP
            timeout. These defaults are only a fallback for callers that
            don't pass explicit values — `init_rate_limiter` always passes
            the `Settings`-derived values, so there is one source of truth.
        socket_timeout: Forwarded to the underlying redis client. Should
            match `Settings.redis_socket_timeout_seconds`.
        health_check_interval: Forwarded to the underlying redis client.
            Should match `Settings.redis_health_check_interval_seconds`.

    Returns:
        Storage instance (Redis or Memory).
    """
    if not redis_url:
        return MemoryStorage()
    # limits.aio's default async Redis implementation is coredis, which isn't
    # in this project's dependency tree. redispy (the plain `redis` package,
    # already a dependency and used elsewhere via redis.asyncio — see
    # src/core/redis.py) has async support and works as a drop-in.
    return RedisStorage(
        redis_url,
        implementation="redispy",
        socket_connect_timeout=socket_connect_timeout,
        socket_timeout=socket_timeout,
        health_check_interval=health_check_interval,
    )


def init_rate_limiter(settings: Settings) -> None:
    """Initialize the global rate limiter storage.

    Args:
        settings: Application settings.
    """
    global _limiter_storage
    # Same timeouts as the shared redis-py pool (src/core/redis.py) — this is
    # a second, independent Redis client and without these it has no bound at
    # all, stalling auth requests until the OS-level TCP timeout.
    _limiter_storage = create_storage(
        settings.redis_url,
        socket_connect_timeout=settings.redis_socket_connect_timeout_seconds,
        socket_timeout=settings.redis_socket_timeout_seconds,
        health_check_interval=settings.redis_health_check_interval_seconds,
    )
    logger.info("rate_limiter.initialized", backend="redis" if settings.redis_url else "memory")

    if settings.trusted_ip_header == "none" and not settings.debug:
        logger.warning(
            "rate_limiter.trusted_ip_header_unset",
            hint=(
                "trusted_ip_header is 'none' outside debug mode — rate limiting keys "
                "on the raw ASGI connection address, which in production is almost "
                "always a single load-balancer/proxy IP shared by every client. Set "
                "TRUSTED_IP_HEADER=cf-connecting-ip (behind Cloudflare) or "
                "x-forwarded-for (behind a generic reverse proxy, plus "
                "TRUSTED_PROXY_HOPS) so per-client limits are actually per-client."
            ),
        )


def get_rate_limiter_storage() -> Storage:
    """Get the initialized rate limiter storage.

    Returns:
        Storage instance.

    Raises:
        RuntimeError: If storage is not initialized.
    """
    if _limiter_storage is None:
        raise RuntimeError("Rate limiter storage not initialized")
    return _limiter_storage


def get_real_ip(request: Request[Any, Any, Any], settings: Settings) -> str:
    """Extract the real client IP address from the configured trusted source.

    Trusts only the header configured via ``settings.trusted_ip_header`` —
    never the leftmost X-Forwarded-For entry, which is fully client-controlled
    and lets any caller mint a fresh rate-limit bucket per request. With no
    trusted header configured ("none", the default), falls back to the raw
    ASGI connection address only.

    Args:
        request: The incoming request.
        settings: Application settings (trusted_ip_header / trusted_proxy_hops).

    Returns:
        The client IP address string.
    """
    if settings.trusted_ip_header == "cf-connecting-ip":
        if ip := request.headers.get("CF-Connecting-IP"):
            return ip.strip()
    elif (
        settings.trusted_ip_header == "x-forwarded-for"
        and (forwarded_for := request.headers.get("X-Forwarded-For"))
        and (parts := [p.strip() for p in forwarded_for.split(",") if p.strip()])
    ):
        # Rightmost-minus-hops: the entry appended by the trusted proxy
        # closest to us, never the client-supplied leftmost entry.
        idx = max(0, len(parts) - 1 - settings.trusted_proxy_hops)
        return parts[idx]

    return request.client.host if request.client else "127.0.0.1"


@dataclass(frozen=True, slots=True)
class RateLimitOutcome:
    """The moving-window decision and response headers for one rate-limit hit."""

    allowed: bool
    retry_after: int | None
    limit: int | None
    remaining: int | None
    reset_time: int | None


async def hit_rate_limit(
    key: str, limit: RateLimitItem, *, route: str = "mcp_tool"
) -> RateLimitOutcome:
    """Increment one shared Redis rate-limit key, failing open on storage outages.

    Args:
        key: Stable key shared by all callers of this limit.
        limit: Parsed limits library rule.
        route: Safe route label for the existing storage warning.
    """
    limiter = MovingWindowRateLimiter(get_rate_limiter_storage())
    try:
        allowed = await limiter.hit(limit, key)
        stats = await limiter.get_window_stats(limit, key)
    except (RedisError, OSError) as exc:
        logger.warning(
            "rate_limit.storage_error",
            route=route,
            error=str(exc),
            error_type=type(exc).__name__,
        )
        return RateLimitOutcome(
            allowed=True, retry_after=None, limit=None, remaining=None, reset_time=None
        )

    reset_time = int(stats.reset_time)
    retry_after = max(0, reset_time - int(time.time())) if not allowed else None
    return RateLimitOutcome(
        allowed=allowed,
        retry_after=retry_after,
        limit=limit.amount,
        remaining=max(0, stats.remaining),
        reset_time=reset_time,
    )


@lru_cache(maxsize=32)
def parse_rate_limit(limit: str) -> RateLimitItem:
    """Parse a settings limit once for each configured string."""
    return parse(limit)


def build_rate_limit_config(settings: Settings) -> dict[str, str]:
    """Build the route configuration mapping for the middleware.

    Args:
        settings: Application settings containing limit strings.

    Returns:
        Dictionary mapping '{METHOD} {path}' to limit strings.
    """
    oauth_provider_routes = {
        f"GET /v1/auth/oauth/{provider.value}/{step}": settings.rate_limit_oauth_authorize
        for provider in OAuthProvider
        for step in ("authorize", "callback")
    }
    return {
        **oauth_provider_routes,
        "POST /v1/auth/oauth/exchange": settings.rate_limit_oauth_exchange,
        "POST /v1/auth/oauth/signup-info": settings.rate_limit_oauth_exchange,
        "POST /v1/auth/oauth/complete-signup": settings.rate_limit_oauth_complete_signup,
        "POST /v1/auth/register": settings.rate_limit_register,
        "POST /v1/auth/login": settings.rate_limit_login,
        "POST /v1/auth/forgot-password": settings.rate_limit_forgot_password,
        "POST /v1/auth/resend-verification": settings.rate_limit_resend_verification,
        "POST /v1/auth/content-cookie": settings.rate_limit_content_cookie,
        "POST /v1/events/sse-ticket": settings.rate_limit_sse_ticket,
        "POST /v1/feedback": settings.rate_limit_feedback,
        # MCP's OAuth endpoints: anyone may call them
        f"POST {REGISTRATION_PATH}": settings.rate_limit_mcp_register,
        f"GET {AUTHORIZATION_PATH}": settings.rate_limit_mcp_authorize,
        f"POST {TOKEN_PATH}": settings.rate_limit_mcp_token,
        f"POST {REVOCATION_PATH}": settings.rate_limit_mcp_token,
    }


class RateLimitMiddleware(MiddlewareProtocol):
    """Middleware for rate limiting specific routes.

    Checks requests against configured limits using the limits library.
    Returns 429 Too Many Requests with Retry-After header on limit breach.
    """

    def __init__(self, app: ASGIApp, config: dict[str, str]) -> None:
        """Initialize middleware.

        Args:
            app: The next ASGI app in the chain.
            config: Mapping of 'METHOD /path' strings to limits strings (e.g. '5/hour').
        """
        self.app = app

        # Parse limits once during initialization
        self.route_limits = {}
        for route_key, limit_str in config.items():
            self.route_limits[route_key] = parse(limit_str)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Handle incoming ASGI request."""
        if scope["type"] != ScopeType.HTTP:
            return await self.app(scope, receive, send)

        request: Request[Any, Any, Any] = Request(scope)
        method = request.method
        # Litestar routes "/x" and "/x/" to the same handler, so normalise
        # before the exact-match lookup — otherwise a trailing slash would
        # bypass the limit (and alternating spellings would double the budget).
        path = request.url.path.rstrip("/") or "/"
        route_key = f"{method} {path}"

        limit_item = self.route_limits.get(route_key)

        if not limit_item:
            # Route not rate limited, pass through
            return await self.app(scope, receive, send)

        # Resolved fresh per request (not captured at middleware construction,
        # which happens once at app-creation time) so trust-mode config is
        # never stale relative to the currently active Settings.
        ip = get_real_ip(request, get_settings())

        # We form a unique key using the route and the IP
        key = f"rate_limit:{route_key}:{ip}"

        # Fail OPEN on storage trouble, matching TokenRevocationService's
        # documented posture (issue #142 F4). Rate limiting is abuse control,
        # not authorization: briefly admitting unthrottled traffic during a
        # Redis outage is strictly better than 500-ing every login. Logged at
        # warning so the degradation is visible rather than silent. Narrow
        # catch — a `limits` programming error or a bad limit string must
        # still surface, so only the two storage calls are wrapped, not the
        # rest of the request.
        outcome = await hit_rate_limit(key, limit_item, route=route_key)
        if outcome.limit is None:
            return await self.app(scope, receive, send)

        limit = outcome.limit
        remaining = outcome.remaining
        reset_time = outcome.reset_time
        if remaining is None or reset_time is None:
            return await self.app(scope, receive, send)

        if not outcome.allowed:
            retry_after = outcome.retry_after or 0

            logger.warning("rate_limit.exceeded", ip=ip, route=route_key)

            response = Response(
                content=ErrorEnvelope(
                    error="rate_limited",
                    message=f"Too many requests. Try again in {retry_after} seconds.",
                    status_code=HTTP_429_TOO_MANY_REQUESTS,
                    detail={"retry_after": retry_after},
                ),
                status_code=HTTP_429_TOO_MANY_REQUESTS,
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(reset_time),
                },
            )
            asgi_response = response.to_asgi_response(app=None, request=request)
            return await asgi_response(scope, receive, send)

        # Inject rate limit headers into every non-429 response
        rate_limit_headers = [
            (b"x-ratelimit-limit", str(limit).encode()),
            (b"x-ratelimit-remaining", str(remaining).encode()),
            (b"x-ratelimit-reset", str(reset_time).encode()),
        ]

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": list(message.get("headers", [])) + rate_limit_headers,
                }
            await send(message)

        return await self.app(scope, receive, send_with_headers)
