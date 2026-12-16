# Rate limiting middleware

Scope: Redis failure posture for `src/api/middleware/`.

## Invariants

- **Rate limiter failure posture**: `RateLimitMiddleware` (`src/api/middleware/rate_limit.py`) fails OPEN on Redis storage errors from `limiter.hit`/`get_window_stats` — logs `rate_limit.storage_error` at `warning` and lets the request through with no `X-RateLimit-*` headers, rather than 500ing login/register/content-cookie. This matches `TokenRevocationService.is_revoked`'s established fail-open posture for the same dependency (rate limiting is abuse control, not authorization). The rate limiter uses its own independent Redis client (`limits.aio.storage.RedisStorage`, not the pools above) but is configured with the same `Settings`-derived socket timeouts so it can't stall the auth path waiting on a hung backend.

## Gotchas

- Redis failures follow the explicit rate-limit posture in this document.

## Tests that guard this

- `tests/unit/test_rate_limit_middleware.py`
