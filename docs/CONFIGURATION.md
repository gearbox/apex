# Apex Configuration Reference

Configuration is loaded from environment variables and/or a `.env` file in the project root.
Variable names are **case-insensitive**. Start from the provided template:

```bash
cp .env.example .env
```

## Where values come from

Development and production use `deploy/with-secrets.sh` to inject values from the matching
encrypted `apex-secrets` SOPS document into each command's environment. Precedence is:

1. SOPS document values
2. Values already exported in the shell
3. `.env` in development, or `config.env` in production
4. Docker Compose defaults

Development keeps non-secret settings in `.env`. Production keeps non-secret settings in
`apex-secrets/environments/prod/config.env`. `APEX_SECRETS=off` disables SOPS only for
development; in that mode, put local secrets in `.env` explicitly.

---

## ⚠️ Required Settings (no working defaults)

These must be explicitly set before the service will function correctly in any real environment.

| Variable | Why it's required |
|----------|-------------------|
| `JWT_SECRET_KEY` | Default is a hardcoded placeholder string — **unsafe in any environment**. Signs all access and refresh tokens; must be a strong random secret. |
| `DATABASE_URL` | Default points to `localhost` — must match your actual PostgreSQL instance. |
| `R2_ACCOUNT_ID` | No default — R2 storage is disabled if missing; all upload/output endpoints return `503`. |
| `R2_ACCESS_KEY_ID` | No default — required for R2 S3-compatible authentication. |
| `R2_SECRET_ACCESS_KEY` | No default — required for R2 S3-compatible authentication. |
| `XAI_API_KEY` | No default — Grok image/video generation is disabled if missing. |
| `COMFYUI_HOST` | Default `127.0.0.1` only works when ComfyUI runs on the same machine. |

> **`JWT_SECRET_KEY` action required:** The current default is `"CHANGE_ME_IN_PRODUCTION_USE_STRONG_SECRET_KEY_256_BITS"`.
> The service starts without error but is **critically insecure** — anyone can forge tokens.
> A `@model_validator` that hard-fails startup on weak/default values should be added to `src/core/config.py`.
> Generate a proper key with:
> ```bash
> python -c "import secrets; print(secrets.token_urlsafe(32))"
> ```

---

## Full Settings Reference

### JWT Authentication

Controls access and refresh token signing. All JWTs are signed with HS256 by default.
Refresh tokens are stored in the database (not as JWTs); only access tokens are issued as JWTs.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `JWT_SECRET_KEY` | `"CHANGE_ME_..."` | `str` | **⚠️ Must be changed.** HMAC secret for signing access tokens. Any change immediately invalidates all existing tokens. |
| `JWT_ALGORITHM` | `HS256` | `str` | JWT signing algorithm. `HS256` is standard; `RS256` requires key pair setup. |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | `15` | `int (1–60)` | Lifetime of access tokens. Short values improve security; clients must refresh more often. Still deliberately not raised even though revocation now exists (see the field's docstring in `src/core/config.py`) — 15 minutes remains the containment window for a credential compromised between revocation checks (e.g. Redis down at the moment of theft). |
| `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | `7` | `int (1–30)` | Lifetime of refresh tokens. Stored in the database; revoked on logout. |
| `JWT_ISSUER` | `apex-api` | `str \| None` | Optional `iss` claim embedded in tokens. Validated on decode. Set to `None` to disable. |

> **Access-token revocation (issue #142):** access tokens are stateless JWTs, but `auth_guard` /
> `content_auth_guard` now also reject a token if `REDIS_URL` is configured and `TokenRevocationService`
> (`src/api/services/token_revocation.py`) says so — either its `iat` is at or before the caller's most
> recent bulk "revoke all sessions" event (`logout-all`, password change/reset, deactivation, refresh-token
> reuse detection), or its specific `jti` was denylisted by a single-device `POST /v1/auth/logout`. See
> `REDIS_URL` below for the fail-open behavior when Redis is unset or unavailable.
>
> **NTP is a hard requirement on every API host.** The bulk-revocation epoch is now written from
> Redis's own clock (`TIME`, round 2 F1b) so multiple API replicas can't disagree with each other about
> *when* a revocation happened — but a token's `iat` is still stamped by the minting instance's local
> clock, and the comparison is `iat <= epoch`. An API host with a clock running noticeably behind Redis's
> can mint tokens that outlive a revocation meant to kill them.

---

### Content Authentication Cookie

Controls `apex_content`, the HttpOnly cookie that authorizes `GET /v1/content/*` (media reads)
without a `Bearer` header — separate from and much longer-lived than the JWT access token above.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `CONTENT_COOKIE_TTL_HOURS` | `24` | `int (1–168)` | Lifetime of the content cookie / its underlying `type: "content"` JWT. Deliberately **not** symmetric with `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` — see `Settings.content_cookie_ttl_hours`'s docstring in `src/core/config.py` for why raising this is safe while raising the access token TTL is not. |
| `CONTENT_COOKIE_NAME` | `apex_content` | `str` | Name of the Set-Cookie key. |

The `Secure` attribute is not independently configurable — it's derived from `debug` (`Settings.content_cookie_secure`), off only in local dev so the cookie is still stored over plain `http://localhost`.

---

### ComfyUI Connection

Controls how Apex connects to the ComfyUI backend that executes generation workflows.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `COMFYUI_HOST` | `127.0.0.1` | `str` | Hostname or IP of the ComfyUI server. Change to the remote host or GPU node IP when ComfyUI is not co-located. |
| `COMFYUI_PORT` | `8188` | `int` | TCP port ComfyUI listens on. Must match the `--port` flag passed to ComfyUI. |

> **Computed:** `COMFYUI_BASE_URL` is derived as `http://{COMFYUI_HOST}:{COMFYUI_PORT}` and
> cannot be set directly.

---

### API Server

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `API_HOST` | `0.0.0.0` | `str` | Interface to bind. Use `127.0.0.1` to restrict to localhost when behind a reverse proxy. |
| `API_PORT` | `8000` | `int` | TCP port the Litestar API listens on. |
| `DEBUG` | `false` | `bool` | Enables debug mode: detailed tracebacks and verbose logging. **Never enable in production.** |

> **⚠️ Same-origin reverse-proxy hazard (`Clear-Site-Data`):** every session-ending endpoint
> (`POST /v1/auth/logout`, `POST /v1/users/me/logout-all`, `POST /v1/users/me/password`,
> `POST /v1/auth/reset-password`, `DELETE /v1/users/me`) sends
> `Clear-Site-Data: "cache", "storage"` (`CLEAR_SITE_DATA_HEADER`,
> `src/api/security/response_headers.py`). `"storage"` clears storage for the origin that
> *sent* the header. Today the API and the frontend are separate origins (`APP_URL_<PRODUCT>` on its own
> host/port vs. `API_HOST`/`API_PORT`, e.g. `api.` vs. the app host in production), so this only
> clears the API origin — which holds nothing but cached content-proxy responses. If the API is
> ever reverse-proxied same-origin with the frontend (e.g. under `/api` on the app domain behind
> the `API_HOST=127.0.0.1` setup above), `"storage"` would instead clear the **frontend's**
> storage on every logout — including service worker registrations, unregistering the PWA worker
> and breaking offline behavior and push until the next load re-registers it. Keep the API on its
> own origin, or drop `"storage"` from the header before ever proxying same-origin.

---

### Database (PostgreSQL)

Apex uses SQLAlchemy 2.1 async via `asyncpg`. The URL **must** use the `postgresql+asyncpg://`
scheme — the synchronous `postgresql://` scheme will fail at startup.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `DATABASE_URL` | `postgresql+asyncpg://apex:apex@localhost:5432/apex` | `str` | Full async DSN. Format: `postgresql+asyncpg://<user>:<password>@<host>:<port>/<dbname>` |
| `DB_POOL_SIZE` | `5` | `int` | Persistent connections in the pool. Increase for high request concurrency. |
| `DB_MAX_OVERFLOW` | `10` | `int` | Additional connections allowed under burst load. Total max = `DB_POOL_SIZE + DB_MAX_OVERFLOW`. |
| `DB_ECHO` | `false` | `bool` | Logs every SQL statement via SQLAlchemy. Very verbose — use only to debug queries or migration issues. |

> Run `alembic upgrade head` against the configured database before first start.
> Alembic reads `DATABASE_URL` from settings at runtime.

---

### Cloudflare R2 Storage

User uploads and generation outputs are stored in Cloudflare R2. All three credential
variables must be non-empty or the service starts without storage and upload/output endpoints
return `503`.

Obtain credentials from **Cloudflare Dashboard → R2 → Manage R2 API Tokens**
(Object Read & Write permissions on the target bucket).

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `R2_ACCOUNT_ID` | *(empty)* | `str` | Cloudflare account ID. Found in the dashboard URL or R2 overview page. |
| `R2_ACCESS_KEY_ID` | *(empty)* | `str` | R2 API token access key ID. |
| `R2_SECRET_ACCESS_KEY` | *(empty)* | `str` | R2 API token secret. Only shown once at creation — store it immediately. |
| `R2_BUCKET_NAME` | `apex-user-content` | `str` | Target R2 bucket. Must exist before starting the service — Apex does not create it. |

> **Storage key layout:**
> - Uploads: `users/{user_id}/uploads/{file_id}.{ext}`
> - Outputs: `users/{user_id}/outputs/{job_id}/{file_id}.{ext}`

---

### Cloudflare R2 Public Assets Bucket

A second, **dedicated public** R2 bucket for static assets served directly to browsers —
currently: cached payment currency logos, fetched from the provider at sync time and
re-served from our own origin so a browser never loads an unvetted third-party image.
This must be a bucket separate from `R2_BUCKET_NAME` above: that bucket is private and
served only through the cookie-authenticated content proxy, and making it public would
gut that auth model entirely.

Shares the same R2 account credentials (`R2_ACCOUNT_ID`/`R2_ACCESS_KEY_ID`/
`R2_SECRET_ACCESS_KEY`) as the user-content bucket — only the bucket name and public
domain differ.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `R2_PUBLIC_ASSETS_BUCKET` | `None` | `str \| None` | Target bucket for public assets. Must exist before starting the service. |
| `R2_PUBLIC_ASSETS_URL_BASE` | `None` | `str \| None` | Public custom domain fronting the bucket, e.g. `https://assets.yourdomain.com`. |

**One-time setup per environment:**
1. Create a new R2 bucket (e.g. `apex-public-assets`), distinct from the user-content bucket.
2. In the Cloudflare dashboard, attach a public custom domain to that bucket.
3. Set both variables above to the bucket name and domain.

Both variables are optional and must be set together — when either is unset, the service
logs a single `payment_currency.logo_cache_disabled` warning at startup and skips logo
caching entirely; currency availability/metadata sync is unaffected, and
`GET /v1/billing/currencies` serves `logo_url: null` for every entry. Cached logos are
uploaded with `Cache-Control: public, max-age=31536000, immutable` (they're content-addressed
by SHA-256, so the same key is always the same bytes).

**R2 API token scope:** the app's R2 API token must carry **Object Read & Write on the
assets bucket in addition to the content bucket** (`R2_BUCKET_NAME`) — a token scoped to
only the content bucket returns `403 Forbidden` (not `404`) on `HeadObject` against the
assets bucket, which is what a scope gap looks like in logs. A misconfigured/unreachable
assets bucket degrades gracefully (per-run circuit breaker after the first storage
failure — see `payment_currency.logo_storage_unavailable` at error level), but startup
also runs a best-effort probe against the assets bucket and logs
`payment_currency.logo_storage_probe_failed` at error level if it can't reach it, so a
scope gap is visible in the first screen of boot logs rather than 33 minutes later inside
a request.

---

### Rate Limiting

Controls rate limits for authentication endpoints using Redis sliding-window counters (or fallback to memory).

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `REDIS_URL` | `None` | `str \| None` | Redis URL (e.g., `redis://localhost:6379/0`). If missing, falls back to single-process in-memory limits. Also backs `TokenRevocationService` (issue #142, access-token revocation — see the JWT Authentication section above): without it, `logout`/`logout-all`/password-change/deactivation/reset still revoke refresh tokens as before, but live access tokens and content cookies are not denylisted until they expire naturally. A Redis outage after startup degrades the same way (fail-open) rather than rejecting authenticated requests — a circuit breaker (see `REDIS_SOCKET_*_TIMEOUT_SECONDS` below) bounds the cost: round 3 trips it in ~0ms on a refused/reset connection (2 consecutive failures) or ~150ms on a slow/hung one (3 consecutive failures, since that case is ambiguous — a GC pause can look the same), reserves exactly one half-open probe per 5s window instead of a thundering herd of concurrent probes, and — as of round 3 — is shared with `get_current_epoch` (the refresh-rotation backstop check), not just `is_revoked`. Logged once as `authrev.circuit_opened` / `authrev.circuit_closed` rather than per request. This checker never gates `GET /health/ready` (round 3) — it is diagnostic-only by design (see `GET /v1/admin/health` for its live status), since failing readiness on it would pull the whole API fleet out of rotation, exactly the outage the fail-open posture exists to prevent. |
| `REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS` | `0.25` | `float (0–5.0]` | TCP connect timeout for the Redis pool (issue #142 F4). `TokenRevocationService.is_revoked`/`get_current_epoch` run on every authenticated request/refresh, so this must stay small — see `src/core/redis.py`'s `init_redis_pool`. |
| `REDIS_SOCKET_TIMEOUT_SECONDS` | `0.05` | `float (0–5.0]` | Redis socket read/write timeout, same rationale (lowered from `0.25` in round 3 — a healthy same-network Redis answers in low single-digit ms, so 50ms is roughly an order of magnitude of headroom; measure your actual `MGET` p99 before raising it). Combined with `retry_on_timeout=False`, a timeout fails straight into `TokenRevocationService`'s fail-open branch instead of silently retrying. |
| `REDIS_HEALTH_CHECK_INTERVAL_SECONDS` | `30.0` | `float (0–300.0]` | How often redis-py proactively PINGs idle pooled connections (issue #142 G3b), so a connection gone stale while unused is caught and replaced before it can produce a spurious `TokenRevocationService` failure mid-request. |
| `RATE_LIMIT_REGISTER` | `5/hour` | `str` | Limit on register endpoint per IP. |
| `RATE_LIMIT_LOGIN` | `10/minute` | `str` | Limit on login endpoint per IP. |
| `RATE_LIMIT_FORGOT_PASSWORD` | `3/hour` | `str` | Limit on forgot-password endpoint per IP. |
| `RATE_LIMIT_RESEND_VERIFICATION` | `3/hour` | `str` | Limit on resend-verification endpoint per IP. |
| `RATE_LIMIT_OAUTH_AUTHORIZE` | `20/minute` | `str` | Limit on `GET /v1/auth/oauth/{provider}/authorize` and `/callback` per IP (one entry per provider, generated from `OAuthProvider`). |
| `RATE_LIMIT_OAUTH_EXCHANGE` | `20/minute` | `str` | Limit on `POST /v1/auth/oauth/exchange` and `/signup-info` per IP. |
| `RATE_LIMIT_OAUTH_COMPLETE_SIGNUP` | `5/hour` | `str` | Limit on `POST /v1/auth/oauth/complete-signup` per IP (parity with register). |
| `RATE_LIMIT_MCP_REGISTER` | `300/hour` | `str` | Limit on `POST /oauth/register` per client IP as seen through `TRUSTED_IP_HEADER`. Server-side MCP clients share their platform egress IP across users, so size this for the platform. |
| `RATE_LIMIT_MCP_AUTHORIZE` | `30/minute` | `str` | Limit on `GET /oauth/authorize` per IP. |
| `RATE_LIMIT_MCP_TOKEN` | `600/minute` | `str` | Limit on `POST /oauth/token` and `POST /oauth/revoke` per client IP as seen through `TRUSTED_IP_HEADER`. Server-side MCP clients share their platform egress IP across users, so size this for the platform. |
| `RATE_LIMIT_FEEDBACK` | `10/hour` | `str` | Limit on `POST /v1/feedback` (in-product problem reports) per IP. Counted before authentication. Operator Telegram bursts are further bounded by each admin's `min_interval_seconds` on `feedback.submitted`. |

> **Redis durability (issue #142 F3):** `docker-compose.yml`'s `redis` service runs with
> `--appendonly yes --appendfsync everysec` — without AOF, a Redis restart can lose every revocation
> event (logout-all, password change/reset, reuse detection) written since the last RDB snapshot,
> silently un-revoking credentials that should stay dead. `everysec` bounds worst-case loss to one
> second at a small constant fsync cost — the right trade for a security control. Do not remove this
> flag when customizing Redis deployment outside Docker Compose.

---

### xAI Grok API

Used for AI image and video generation via the xAI SDK (gRPC). When `XAI_API_KEY` is empty
the `GrokClient` raises at construction and all Grok-backed endpoints are unavailable.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `XAI_API_KEY` | *(empty)* | `str` | xAI API key. Required for all Grok image/video generation. Obtain from [console.x.ai](https://console.x.ai). |
| `XAI_API_BASE_URL` | `https://api.x.ai` | `str` | xAI API base URL. Override only if using a proxy or a different region endpoint. |
| `XAI_TIMEOUT` | `300` | `int (30–900)` | gRPC call timeout in seconds. Video generation can be slow; the default 5 min is generous but safe. |
| `GROK_VIDEO_POLL_INTERVAL` | `5` | `int (1–60)` | Seconds between polls when the Grok video worker checks async job status. Lower reduces latency; higher reduces API call volume. |
| `GROK_VIDEO_MAX_POLL_TIME` | `600` | `int (60–1800)` | Maximum total seconds the video worker polls before marking a job as timed out. |
| `GROK_VIDEO_FINALIZATION_LEASE_SECONDS` | `120` | `int (30–900)` | PostgreSQL-time takeover lease for completed-video materialization. Expiry permits a new claimant, but does not invalidate the current token by itself. |
| `GROK_VIDEO_WORKER_IN_PROCESS` | `true` | `bool` | Run the `grok_video_poller` worker in the API process. Opt-out: set `false` only when a standalone `python -m src.workers.grok_video` runs the poller (shared leader lease). The receipt reconciler runs in-process regardless of this flag. |
| `GROK_MODERATION_BILLING_POLICY` | `charge` | `charge` \| `refund` | Whether an accepted xAI moderation rejection retains the debit or receives a refund. This is applied by both in-process and standalone video workers. |

> **Materialization migration and operations:** migration 033 adds product-scoped durable
> materialization-attempt and storage-cleanup records. Before it remaps duplicate generation outputs,
> it validates that metadata and tags belong to the canonical output's product and user; ambiguous
> metadata conflicts abort the migration before persistent changes. Tag memberships are merged
> losslessly. The retention worker must continue to run for every configured product so its scoped
> outbox records are reconciled.

---

### Alibaba Model Studio (Wan 3.0 video)

Serves `wan3.0-video` (T2V, I2V, FLF2V, V2V, R2V) over Model Studio's REST API. The provider is
enabled when both `MODEL_STUDIO_BASE_URL` and `MODEL_STUDIO_API_KEY` are set. The model row is
seeded **disabled** with **no prices**: create one pricing rule per resolution from the console
prices, then enable the model in admin. Frontend contract: `docs/contracts/wan-video-contract.md`.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `MODEL_STUDIO_BASE_URL` | *(empty)* | `str` | Workspace host, e.g. `https://<workspace>.ap-southeast-1.maas.aliyuncs.com`. Must be `https` with no path or trailing slash; startup fails otherwise. |
| `MODEL_STUDIO_API_KEY` | *(unset)* | `secret` | Primary `sk-` key. Never logged. |
| `MODEL_STUDIO_TIMEOUT_SECONDS` | `60` | `int (10–300)` | Timeout for each HTTP call. |
| `WAN_VIDEO_POLL_INTERVAL` | `15` | `int (5–60)` | Seconds between status polls (upstream recommends ~15). |
| `WAN_VIDEO_MAX_POLL_TIME` | `1800` | `int (300–7200)` | Seconds from acceptance before a job times out. Upstream `task_id` and `video_url` expire after 24 h. |
| `WAN_VIDEO_FINALIZATION_LEASE_SECONDS` | `180` | `int (30–900)` | PostgreSQL-time takeover lease for completed-video materialization. `MEDIA_INGEST_VIDEO_DEADLINE_SECONDS` must be ≤ 75 % of this (and of the Grok lease). |
| `WAN_VIDEO_WORKER_IN_PROCESS` | `true` | `bool` | Run the `alibaba_video_poller` worker in the API process. Opt-out: set `false` only when a standalone `python -m src.workers.wan_video` runs the poller (both share one leader lease, so running both is safe). Without any poller, jobs settle only when their owner reads them. The receipt reconciler runs in-process regardless of this flag. |
| `WAN_VIDEO_MAX_CONCURRENT_POLLS` | `8` | `int (1–64)` | Maximum concurrent status polls per worker tick. |
| `WAN_INPUT_URL_TTL_SECONDS` | `3600` | `int (300–86400)` | Lifetime of the presigned R2 URLs passed to Model Studio as inputs. |
| `WAN_MODERATION_BILLING_POLICY` | `refund` | `charge` \| `refund` | Model Studio bills successful tasks only, so a moderation rejection refunds by default. |
| `WAN_UNDELIVERED_OUTPUT_BILLING_POLICY` | `charge` | `charge` \| `refund` | The task succeeded upstream (we were billed) but our download failed. |

Wan and Grok poll independently: each has its own worker (`alibaba_video_poller` /
`grok_video_poller`), leader lease, interval and concurrency limit.

#### Accepted-task receipts (Wan + Grok video)

A video task a provider accepted whose request later failed is recorded on its own small
connection pool and cancelled or absorbed (never charged) by a per-provider reconciler
(`alibaba_video_receipts` / `grok_video_receipts`). See `docs/contracts/wan-video-contract.md` §8.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `VIDEO_TASK_RECEIPT_GRACE_SECONDS` | `60` | `int (10–3600)` | Minimum receipt age before the reconciler touches it. Only covers the commit→`DELETE` gap; the row lock protects slow requests. |
| `VIDEO_TASK_RECEIPT_RECONCILE_INTERVAL_SECONDS` | `30` | `int (5–3600)` | Seconds between reconciler ticks, per provider. |
| `VIDEO_TASK_RECEIPT_RECORD_ATTEMPTS` | `3` | `int (1–5)` | Tries to write a receipt before the `video_task.receipt_unrecorded` ops alert. |
| `VIDEO_TASK_RECEIPT_DB_POOL_SIZE` | `2` | `int (1–10)` | Dedicated receipt pool; separate from `DB_POOL_SIZE`. Counts against PostgreSQL `max_connections` per process. |
| `VIDEO_TASK_RECEIPT_DB_MAX_OVERFLOW` | `2` | `int (0–10)` | Overflow connections for the receipt pool. |
| `VIDEO_TASK_RECEIPT_DB_POOL_TIMEOUT_SECONDS` | `2` | `int (1–30)` | Wait for a receipt-pool connection before retrying. |

**Runbook — `video_task.receipt_unrecorded`:** the alert carries the provider and task id of a
task that is accepted upstream but has no receipt (the database was unreachable on the receipt
pool). Nothing will reconcile it. Cancel it by hand (Model Studio console → task → cancel, only
possible while `PENDING`) or audit its cost by task id; the user was not charged.
**`video_task.orphaned` with `resolution=absorbed`:** the task could not be cancelled and may
still bill the provider account — look up its cost by task id in the provider console.
The reconciler that raises this alert runs in-process in every API deployment with workers
enabled (independently of `*_VIDEO_WORKER_IN_PROCESS`); a standalone worker is optional.

---

### Content & Upload Limits

| Variable | Default | Range | Description |
|----------|---------|-------|-------------|
| `RETENTION_DAYS` | `7` | `1–90` | Days before user content is eligible for automatic cleanup. Applied to both R2 objects and database records. |
| `MAX_UPLOAD_SIZE_MB` | `20` | `1–100` | Hard limit on an individual **image or video** upload, in mebibytes. The app-wide request cap stays at this value; only the storage router admits the larger audio upload cap plus 1 MiB for multipart framing. The storage route answers `400 file_too_large` when the declared kind exceeds its own limit. |
| `AUDIO_UPLOAD_MAX_MB` | `80` | `1–94` | Hard limit on an individual **audio** upload (S2a), in mebibytes. The storage router adds 1 MiB for multipart framing; at the maximum, the 95 MiB body stays below Cloudflare's 100 MB request cap. Duration limits (5 s – 15 min) are not settings. |
| `MEDIA_INGEST_PROVIDER_VIDEO_MAX_MB` | `200` | `20–1000` (≥ `MAX_UPLOAD_SIZE_MB`) | Byte budget for videos *generated by remote providers* (Grok, Wan). Applied while the result streams from the provider CDN (abort above the cap, before buffering) and by the provider-output ingest service. Deliberately separate from `MAX_UPLOAD_SIZE_MB`: a 30 s 1080p Wan output is routinely > 20 MB. An output over the cap settles as `provider_output_not_delivered` and is billed per the provider's undelivered-output policy; watch for the `video_job.output_too_large` log event. |

---

### Account erasure

Closing an account deactivates it. A worker then erases it: files under `users/{id}/` first, then the rows. The privacy policy promises this within 30 days.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `ACCOUNT_ERASURE_ENABLED` | `true` | `bool` | Switch it off only to stop a malfunction. |
| `ACCOUNT_ERASURE_DELAY_DAYS` | `14` | `1–25` | Days between closing and erasing. The rest of the 30 days is time to fix a failure. Also how long an inbox waits before it can earn a second sign-up bonus. |
| `ACCOUNT_ERASURE_INTERVAL_SECONDS` | `3600` | `60–86400` | Seconds between runs. |

No Compose file forwards these: the defaults are the policy. An account that can't be erased makes the `account_erasure` worker unhealthy, and `account_erasure.blocked` or `account_erasure.failed` names it in the log.

### Products

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `SERVED_PRODUCTS` | every product (blank = every product) | JSON array | Products this deployment serves, e.g. `["synthara"]`. A request for any other product is refused as unknown (`400 unknown_product`), and only served products need legal documents, CORS origins and MCP endpoints. **Required in production.** |
| `DEFAULT_PRODUCT` | `vex` | `str` | Product of a `localhost` request, the container health check included. Must be a served product. **Required in production.** |

### Legal Documents

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `LEGAL_DOCUMENTS_DIR` | `legal` | `Path` | Directory containing `manifest.toml` and `{product}/{doc_type}/{YYYY-MM-DD}.md`. Loaded once at startup into the `LegalDocumentRegistry`. Startup **fails** if the manifest and files disagree, if versions are not strictly increasing, if a product's required document has no version effective today (UTC), or — when `ENVIRONMENT=production` — if any document contains `DRAFTING NOTE` or an unfilled `[...]` placeholder (other environments only log `legal.placeholder_detected`). The Docker images copy `legal/` next to `src/`. See `docs/contracts/legal-documents-contract.md`. |

---

### Shared LLM registry

Every feature that calls a chat model (`src/llm`) takes its models from this one registry; a feature that routes work to models by its own setting (the studio does, with `STUDIO_LLM_MODEL_BY_KIND`) names registry keys. Entries speak the OpenAI-compatible `/chat/completions` wire format, so adding a provider is configuration.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `LLM_MODELS` | `{}` (empty value = `{}`) | `json` | Model registry shared by every feature that calls a chat model: a JSON object `key → entry`. Entry: `base_url` (https origin + path up to, **not** including, `/chat/completions`), `api_key_env` (the **name** of a process environment variable that holds the key — it must be a real env var, e.g. from compose `env_file`; the key is never configured here and never logged), `model`, `structured_output` (`json_schema` default \| `json_object`), `max_output_tokens` (256–32000, default 8000), `timeout_s` (5–300, default 90), `temperature` (optional), `extra_body` (merged into the request last; may not set `model`, `messages` or `response_format`), `supports_streaming` (bool, default `false`: the endpoint streams a chat completion — required of any model a streaming consumer, the artist chat, is routed to). Two entries ship in `.env.example`, both with `supports_streaming: true`: `grok` and `qwen`. |
| `LLM_DEFAULT_MODEL` | `grok` | `str` | Registry key used by every consumer without a routing setting of its own. Must be a key of `LLM_MODELS` when a feature that calls a model is enabled. |

**When it is checked.** The *shape* of every `LLM_MODELS` entry (https `base_url`, non-blank `api_key_env` and `model`, no protected `extra_body` key) is validated at startup whenever `LLM_MODELS` is non-empty, whatever is enabled. **API keys are read from the environment, and the registry and its HTTP client are built, only when a feature that calls a model is switched on** (`Settings.llm_required`; today `STUDIO_ENABLED` **and** `STUDIO_RUNS_ENABLED`, or `STUDIO_ENABLED` **and** `STUDIO_CHAT_ENABLED`), so a disabled feature never blocks boot on a missing key. A feature that is on needs a usable registry: an empty `LLM_MODELS`, an unknown `LLM_DEFAULT_MODEL`, an unknown per-feature routing value, or a missing / empty API-key variable fails startup, naming the setting and never a value.

---

### Media Project Studio

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `STUDIO_ENABLED` | `false` | `bool` | Global kill switch for `/v1/studio/*`. Studio is exposed only when this is `true` **and** the resolved product lists the `studio` feature (both `vex` and `synthara` do). Otherwise every studio route answers `404` — before authentication and before any DB access — so a disabled feature is indistinguishable from a route that does not exist. Contract: `docs/contracts/studio-contract.md`. |
| `STUDIO_RUNS_ENABLED` | `false` | `bool` | Separate kill switch for LLM spend. When `false` run routes answer `404` and the run worker is not started. When `true`, startup fails unless the shared model registry (`LLM_MODELS`, `LLM_DEFAULT_MODEL`) is non-empty and valid and `STUDIO_LLM_MODEL_BY_KIND` names only its keys and no LangSmith / LangChain tracing is enabled (`LANGSMITH_TRACING`, `LANGCHAIN_TRACING_V2` truthy, or `LANGSMITH_API_KEY` / `LANGCHAIN_API_KEY` set) — prompts must reach the LLM provider only. Run kinds (`plan`, `lyrics`, `revise_lyrics`, `storyboard`, `shot_prompt`, `promo`) send their request and applicable track/artist context to the configured provider. Only has effect together with `STUDIO_ENABLED`. |
| `STUDIO_LLM_MODEL_BY_KIND` | `{}` | `json` | The studio's own routing: optional `kind → LLM_MODELS key`; a kind without an entry uses `LLM_DEFAULT_MODEL`. The env templates set `{"plan":"qwen"}` (grok plan runs ran into the run deadline); a deployment sets it in its env file or stack environment. An empty value means the default (`{}`). When runs are enabled every value must be a key of `LLM_MODELS` (startup fails naming `studio_llm_model_by_kind[<kind>]`). Users never choose the model. |
| `STUDIO_RUN_PRICES` | `{"plan":1,"lyrics":1,"revise_lyrics":1,"storyboard":1,"shot_prompt":1,"promo":1}` | `json` | Tokens per run kind (each `>= 0`; a map without `storyboard`, `shot_prompt` or `promo` gets `1` for it), shown by `GET /v1/studio/prices` when planner runs are enabled, reserved when the run is accepted and refunded in full when it fails or is cancelled. `0` writes no ledger rows. `shot_prompt` is the LLM price of the "AI" rewrite of a take's prompt; the take itself is priced by the generation catalog. |
| `STUDIO_RUN_DEADLINE_SECONDS` | `180` | `int (30–600)` | Wall-clock budget of one run once it starts. A run past its lease is failed `run_timeout` and refunded; it is never executed twice. |
| `STUDIO_RUN_MAX_CONCURRENT` | `4` | `int (1–16)` | Runs one worker process executes at once. |
| `STUDIO_RUN_MAX_ACTIVE_PER_USER` | `3` | `int` | Queued + running runs one user may have (`409 run_limit_reached`). One active run per track is a database constraint (`409 run_in_progress`). |
| `STUDIO_RUNS_PER_USER_PER_HOUR` | `30` | `int` | Runs one user may have accepted per rolling hour, counted in the database from the usage ledger `studio_usage` (`429 run_rate_limited`). Whatever the price: deleting a track (and its runs) does not give the allowance back. |
| `STUDIO_RUN_WORKER_INTERVAL_SECONDS` | `2` | `int (1–60)` | Seconds between run-worker ticks. |
| `STUDIO_RUN_WORKER_IN_PROCESS` | `true` | `bool` | Start the run worker in this process (leader-elected like the other workers). |
| `STUDIO_CHAT_ENABLED` | `false` | `bool` | Separate kill switch for the **artist chat** ("interview your artist", contract §13). When `false` every chat and memory-draft route answers `404` and the chat sweep worker is not started. Only has effect together with `STUDIO_ENABLED`. When `true`, startup fails (naming the setting, never a value) unless `LLM_MODELS` is non-empty and valid, the chat model is a registry key **with `supports_streaming: true`**, and the memory-draft model is a registry key. Chat text goes to the configured LLM provider and through Redis (live stream) and nowhere else; it is never logged. The reply tasks run in the API process whatever `WORKER_MODE` is; only the sweep is a worker. |
| `STUDIO_CHAT_MODEL` | *(unset = `LLM_DEFAULT_MODEL`; compose: `grok`)* | `str` | `LLM_MODELS` key that answers chat messages. Its entry must have `supports_streaming`. `grok` is the default; set `qwen` to switch. |
| `STUDIO_CHAT_MODEL_BY_PRODUCT` | `{}` (empty value = `{}`) | `json` | Optional product slug → `LLM_MODELS` key (e.g. `{"synthara":"qwen"}`); overrides `STUDIO_CHAT_MODEL` for that product. Same streaming rule; an unknown slug is a startup error. |
| `STUDIO_MEMORY_DRAFT_MODEL` | *(unset = `LLM_DEFAULT_MODEL`; compose: `STUDIO_CHAT_MODEL`)* | `str` | `LLM_MODELS` key that writes memory drafts (a structured call; it need not stream). |
| `STUDIO_CHAT_MESSAGE_PRICE` | `1` | `int (≥ 0)` | Tokens per user message, shown by `GET /v1/studio/prices` when artist chat is enabled, reserved when it is sent and **refunded in full when there is no reply** (provider error, refusal, deadline, shutdown, crash). A reply the client stopped listening to completes and is charged. `0` writes no ledger rows. |
| `STUDIO_MEMORY_DRAFT_PRICE` | `1` | `int (≥ 0)` | Tokens per memory draft, shown by `GET /v1/studio/prices` when artist chat is enabled; refunded in full when it fails. |
| `STUDIO_CHAT_MAX_OUTPUT_TOKENS` | `700` | `int (64–4000)` | Output limit of one reply; a longer reply is kept, `truncated`. |
| `STUDIO_CHAT_REPLY_DEADLINE_SECONDS` | `120` | `int (10–600)` | Wall-clock budget of one reply or memory draft. A row nobody finished is failed `reply_timeout` and refunded by the sweep 30 s after the deadline. |
| `STUDIO_CHAT_MAX_PENDING_PER_USER` | `3` | `int (1–50)` | Replies + memory drafts one user may have pending (`429 chat_rate_limited`). One pending reply per chat is a database constraint (`409 chat_reply_in_progress`). |
| `STUDIO_CHAT_JOBS_PER_USER_PER_HOUR` | `120` | `int` | User messages + memory drafts one user may have accepted per rolling hour, counted in the database from the usage ledger `studio_usage` (`429 chat_rate_limited`). Whatever the price: deleting a chat (or the artist) does not give the allowance back. |
| `STUDIO_CHAT_SWEEP_INTERVAL_SECONDS` | `30` | `int (5–600)` | Seconds between sweeps of orphaned pending replies and drafts (leader-elected). |
| `STUDIO_CHAT_SHUTDOWN_GRACE_SECONDS` | `10` | `int (1–120)` | How long shutdown waits for in-flight replies to be failed (`server_shutdown`) and refunded. |

---

### Studio shot takes

Video takes of storyboard shots (contract §20). A take is a Wan 3.0 generation sent through the ordinary generation path: it needs `STUDIO_ENABLED` and the Wan provider (`MODEL_STUDIO_BASE_URL` / `MODEL_STUDIO_API_KEY`), and an active pricing rule for `alibaba` / `t2v` and `r2v` (per second, per resolution). A render request only **queues** takes; the `studio_take_submitter` worker sends them. There is no separate kill switch: without the Wan provider every take fails `model_not_allowed` at once. The shot prompt and the cast's reference images go to Alibaba Cloud Model Studio.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `STUDIO_TAKES_IN_FLIGHT_PER_USER` | `3` | `int (1–20)` | Takes one user may have being rendered at once: the submitter sends no more while this many of their jobs are queued or running. Oldest first. |
| `STUDIO_TAKES_QUEUED_PER_USER` | `60` | `int (1–1000)` | Takes one user may have queued or rendering (`409 takes_queue_full`). |
| `STUDIO_TAKES_PER_SHOT` | `20` | `int (1–200)` | Takes one audio version keeps per shot (`409 shot_take_limit`). |
| `STUDIO_TAKE_SUBMIT_INTERVAL_SECONDS` | `3` | `int (1–60)` | Seconds between submitter ticks. |
| `STUDIO_TAKE_SUBMIT_BATCH` | `10` | `int (1–100)` | Takes claimed per tick. |
| `STUDIO_TAKE_WORKER_IN_PROCESS` | `true` | `bool` | Run the submitter (`studio_take_submitter`, leader-elected) in the API process. Set `false` **only** when a standalone worker runs (`python -m src.workers.studio_take`, same environment: it needs the database, Redis, R2 and the `MODEL_STUDIO_*` settings): nothing else sends takes. Running both is safe (one lease). |
| `STUDIO_TAKE_QUEUE_DEADLINE_SECONDS` | `3600` | `int (60–86400)` | A take still queued this long fails `submit_timeout`. It was never sent, so nothing is charged. A long queue (60 takes, 3 at a time) can reach it: the user renders the missing ones again. |
| `STUDIO_TAKE_LEASE_SECONDS` | `120` | `int (30–900)` | How long a claimed take belongs to its claimer. It must outlast one send (the upstream call included); a claimer that dies leaves the take to be claimed again after it. |

> **Operations.** Turning `STUDIO_TAKE_WORKER_IN_PROCESS` off without a standalone worker leaves takes queued (they fail `submit_timeout` after the deadline). `alembic downgrade 066` refuses while any take, pick or `shot_prompt` run exists; it otherwise drops the take and pick tables, `generation_jobs.hidden_from_library` and the `shot_prompt` run kind. Jobs of takes whose audio version or track was deleted stay hidden from the library until retention removes them.

### Studio final cut

The picked takes and the song assembled into one music video with ffmpeg (contract §23). It needs `STUDIO_ENABLED` and R2; no model or provider is called.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `STUDIO_FINAL_CUT_PRICE_TOKENS` | `1` | `int (≥ 0)` | Flat price of one final cut in tokens, reserved when it is requested and refunded if it fails. `0` makes it free. |
| `STUDIO_FINAL_CUTS_IN_FLIGHT_PER_USER` | `2` | `int (1–10)` | Final cuts one user may have queued or running (`429 final_cut_queue_full`). |
| `STUDIO_FINAL_CUTS_PER_AUDIO` | `20` | `int (1–200)` | Final cuts one audio version keeps (`409 final_cut_limit`). |
| `STUDIO_FINAL_CUT_MAX_MB` | `600` | `int (50–2000)` | Largest final cut in MiB: a longer or sharper one is `422 final_cut_too_large` before it is billed. The worker holds the file in memory about twice over, so size its container for 2 × this plus its usual use. |
| `STUDIO_FINAL_CUT_DEADLINE_SECONDS` | `1200` | `int (60–7200)` | Total time for one cut's input reads, downloads and ffmpeg work (`assembly_timeout`). |
| `STUDIO_FINAL_CUT_STORE_SECONDS` | `300` | `int (30–1800)` | Budget for ingesting and uploading the finished cut after the assembly deadline. This is not a timeout; the lease must cover it. |
| `STUDIO_FINAL_CUT_LEASE_SECONDS` | `1500` | `int` | How long a claimed cut is its worker's alone. At least the deadline + store budget, or startup fails. A dead worker's cut is requeued once after it. |
| `STUDIO_FINAL_CUT_FFMPEG_THREADS` | `2` | `int (1–16)` | ffmpeg threads per encode. |
| `STUDIO_FINAL_CUT_INTERVAL_SECONDS` | `5` | `int (1–60)` | Seconds between worker ticks. |
| `STUDIO_FINAL_CUT_WORKER_IN_PROCESS` | `true` | `bool` | Run the assembler (`studio_final_cut_assembler`, leader-elected, one cut at a time) in the API process. Set `false` **only** when a standalone worker runs (`python -m src.workers.studio_final_cut`, same environment: it needs the database, Redis, R2 and ffmpeg): nothing else assembles cuts. |

> **Operations.** With `STUDIO_FINAL_CUT_WORKER_IN_PROCESS=false` and no standalone worker, cuts stay `queued` and their price stays reserved. `alembic downgrade 072` drops the final-cut table, its holds and `user_images.origin`; finished videos stay in the library.

### Suno link

A user connects their **own** suno.com account and imports its songs into studio tracks (contract `docs/contracts/studio-contract.md` §17). Served only when `SUNO_LINK_ENABLED` **and** `STUDIO_ENABLED` are on and the product has the `studio` feature; otherwise every Suno route answers `404`. When it is served, startup **fails, naming the setting and never a value**, if a required setting below is missing or invalid, or `REDIS_URL` is unset (the connect flow's single-use state). Startup makes no call to Suno: discovery is lazy and cached for 24 h.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `SUNO_LINK_ENABLED` | `false` | `bool` | The kill switch. |
| `SUNO_CLIENT_ID` | *(empty)* | `str` | **Required.** This environment's OAuth client at Suno (registered as "Synthara", once, by an operator with the spike script on that environment's host; never at runtime, never twice). |
| `SUNO_CLIENT_SECRET` | *(empty)* | `SecretStr` | **Required.** That client's secret. Never logged. |
| `SUNO_REDIRECT_URI` | *(empty)* | `str` | **Required**, `https`: exactly the registered callback, e.g. `https://staging.synthara.app/v1/integrations/suno/callback`. The frontend must call `POST /v1/integrations/suno/authorize` on this host, or the binding cookie does not come back. |
| `SUNO_DOWNLOAD_HOST_SUFFIXES` | *(empty)* | `str` | **Required.** Comma-separated host suffixes a download URL **and every redirect** may use; set the host of the URL the spike's download returned. A suffix matches on a label boundary (`suno.ai` admits `cdn1.suno.ai`, never `evilsuno.ai`); each needs two labels or more, with no scheme, port, path or wildcard. IP addresses are never admitted. |
| `EXTERNAL_TOKEN_KEYS` | `{}` (empty value = `{}`) | `json` | **Required.** Key ring of connected accounts' tokens: key id (1–32 chars) → base64 of 32 random bytes (`python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`). Tokens are stored only AES-256-GCM encrypted. To rotate: add a key, point `EXTERNAL_TOKEN_ACTIVE_KEY` at it, **keep the old one** until no row uses it (a row moves to the active key on its next refresh). Removing a key a row still uses makes that connection fail until the user reconnects. |
| `EXTERNAL_TOKEN_ACTIVE_KEY` | *(empty)* | `str` | **Required.** The ring id new tokens are encrypted with. |
| `SUNO_DOWNLOAD_FORMAT` | `wav` | `mp3 \| wav` | Preferred format for imported and kept Suno songs. Long songs fall back to MP3 before the download request when the estimated WAV exceeds `AUDIO_UPLOAD_MAX_MB`. |
| `SUNO_HTTP_TIMEOUT_SECONDS` | `20` | `float (≤ 120)` | Timeout of each request to Suno (the download also has a 5-minute overall deadline). |
| `SUNO_IMPORTS_PER_USER_PER_HOUR` | `30` | `int (≥ 1)` | Song imports one user may have accepted per rolling hour, counted in the database from the usage ledger `studio_usage` (`429 suno_import_limit`); deleting audio does not give the allowance back. |
| `SUNO_AUTH_SERVER_METADATA_URL` | `https://studio-api-prod.suno.com/.well-known/oauth-authorization-server/api/v2/external/oauth` | `str` | Suno's OAuth discovery document (RFC 8414), `https`. |
| `SUNO_RESOURCE` | `https://api.suno.com/mcp` | `str` | Resource indicator sent on authorize and token requests; it yields a token for `api.suno.com`. |
| `SUNO_API_BASE_URL` | `https://api.suno.com/v0` | `str` | Suno's REST base, `https`. |
| `SUNO_MCP_URL` | `https://api.suno.com/mcp` | `str` | Suno's MCP endpoint used by the `audio-create` tool. Must be HTTPS. |
| `SUNO_SCOPES` | `api:v0 library:read download offline_access profile:read` | `str` | Requested scopes. A connection needs `library:read`, `download`, and `profile:read` among the granted ones. |

> **Operations.** Turning the switch off hides every route; stored connections stay (encrypted) until the user disconnects or closes the account. `alembic downgrade 063` deletes them, and refuses while any audio version was imported from Suno.

---

### Suno generation

A user generates songs from a track's plan and lyrics on **their own** Suno credits (contract `docs/contracts/studio-contract.md` §18). Creation uses `SUNO_MCP_URL`; other Suno operations use the REST API. Served only when `SUNO_GENERATION_ENABLED`, `SUNO_LINK_ENABLED` **and** `STUDIO_ENABLED` are on and the product has the `studio` feature; otherwise every generation route answers `404` and no generation worker runs. When it is served, startup **fails, naming the setting**, unless `SUNO_DOWNLOAD_HOST_SUFFIXES` covers `suno-data-uploads.s3.amazonaws.com` (the host of a generated song's download) and `SUNO_GENERATE_SCOPES` includes `credits:spend`. Existing connections do not have `credits:spend`: users connect again with "allow generating".

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `SUNO_GENERATION_ENABLED` | `false` | `bool` | The kill switch. |
| `SUNO_GENERATE_SCOPES` | `credits:spend` | `str` | Scopes added to `SUNO_SCOPES` when a user connects with `generate: true`; no other connection asks for them. |
| `SUNO_GENERATIONS_PER_USER_PER_HOUR` | `20` | `int (≥ 1)` | Generations one user may have accepted per rolling hour, counted in the database from the usage ledger `studio_usage` (`429 suno_generation_limit`); deleting nothing gives the allowance back. |
| `SUNO_GENERATIONS_ACTIVE_PER_USER` | `3` | `int (≥ 1)` | Queued plus submitted generations one user may have (`409 suno_generation_busy`). |
| `SUNO_GENERATION_WORKER_IN_PROCESS` | `true` | `bool` | Run the worker (`suno_generation_poller`, leader-elected) in the API process. Set `false` **only** when a standalone worker runs (`python -m src.workers.suno_generation`, same environment): nothing else submits. Running both is safe (one lease). |
| `SUNO_GENERATION_POLL_INTERVAL_SECONDS` | `3` | `float (> 0)` | The worker's tick, and how often a submitted generation is polled. |
| `SUNO_GENERATION_BATCH_SIZE` | `20` | `int (≥ 1)` | Generations claimed per phase (submit, poll) per tick, processed together. |
| `SUNO_GENERATION_SUBMIT_DEADLINE_SECONDS` | `600` | `int (60–86399)` | A submit is retried only this long after the request was accepted. It must stay below the **24 hours** Suno keeps an idempotency key, or a late retry would pay for a second generation. |
| `SUNO_GENERATION_DEADLINE_SECONDS` | `900` | `int (≥ 120)` | A submitted generation whose songs have not settled this long after the submit fails `suno_generation_timeout` (its songs are kept). |

> **Operations.** Turning the switch off hides the routes and stops the worker: queued and submitted generations wait until it is on again (a queued one past its submit deadline then fails without being sent). `alembic downgrade 064` drops the generation lists, the artists' default voices and the `suno_generation` ledger rows; the songs stay in the users' Suno libraries and kept audio versions are untouched.

---

### Audio analysis

"Analyze beats": the tempo, bars and key of a track's audio, found by an analyzer that runs as **its own process** (contract `docs/contracts/studio-contract.md` "Audio analysis"). The API serves the job routes and sweeps the queue; it never runs an analysis. Served only when `AUDIO_ANALYSIS_ENABLED` **and** `STUDIO_ENABLED` are on and the product has the `studio` feature; otherwise the job routes answer `404` and no sweep runs. Reading the analyses of an audio version and choosing one of them (`PATCH /v1/studio/audio/{id}` with `analysis_source`) need only the studio. If no analyzer is running, queued jobs fail `analyzer_unavailable` after `AUDIO_ANALYSIS_QUEUE_TIMEOUT_SECONDS`.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `AUDIO_ANALYSIS_ENABLED` | `false` | `bool` | The kill switch. Forwarded to the API container by the production, staging and Portainer staging compose files; `false` in all of them. |
| `AUDIO_ANALYSIS_MAX_DURATION_SECONDS` | `900` | `int (10–3600)` | Longest audio version that may be analyzed: a longer one is `422 audio_too_long_for_analysis` (`detail.max_seconds`) when requested, and `audio_too_long` if the decoded file turns out longer. |
| `AUDIO_ANALYSIS_DEADLINE_SECONDS` | `300` | `int (10–3600)` | Total time one analysis may spend reading, decoding and analyzing; past it the job fails `timeout`. |
| `AUDIO_ANALYSIS_LEASE_SECONDS` | `600` | `int (≥ 1)` | How long a claimed job is its analyzer's alone. Must be **greater than** the deadline, or startup fails: otherwise a sweep could queue a job that is still running. |
| `AUDIO_ANALYSIS_MAX_ATTEMPTS` | `2` | `int (1–5)` | Claims after which an expired lease fails the job `attempts_exhausted` instead of queueing it again (an analysis the kernel killed for memory retries once, then stops). |
| `AUDIO_ANALYSIS_QUEUE_TIMEOUT_SECONDS` | `1800` | `int (60–86400)` | A job queued this long, counted from when it last entered the queue, fails `analyzer_unavailable`. |
| `AUDIO_ANALYSIS_ACTIVE_JOBS_PER_USER` | `3` | `int (1–20)` | Jobs one user may have queued or running; one more is `429 audio_analysis_rate_limited` (`detail.reason = "active"`). |
| `AUDIO_ANALYSIS_JOBS_PER_USER_PER_HOUR` | `20` | `int (1–1000)` | Jobs one user may create per rolling hour; one more is `429 audio_analysis_rate_limited` (`detail.reason = "hourly"`). Nothing is charged for an analysis. |
| `AUDIO_ANALYSIS_POLL_INTERVAL_SECONDS` | `5` | `int (1–300)` | Seconds between the analyzer's polls of the queue. |
| `AUDIO_ANALYSIS_SWEEP_INTERVAL_SECONDS` | `60` | `int (5–3600)` | Seconds between sweeps of expired leases and stale queued jobs. The sweep runs in the API process (leader-elected), so jobs still fail while no analyzer is up. |
| `AUDIO_ANALYSIS_CHECKPOINT` | `final0` | `final0 \| small0` | Beat This! checkpoint loaded by the standalone analyzer. `final0` is the default; `small0` uses less compute. |
| `AUDIO_ANALYSIS_CHECKPOINT_DIR` | `/opt/beat_this` | `path` | Directory containing the local `final0.ckpt` and `small0.ckpt` files when running the analyzer process outside Docker. The analyzer refuses to start if its selected file is missing. |
| `AUDIO_ANALYSIS_TORCH_THREADS` | `2` | `int (1–16)` | CPU threads used by PyTorch. Keep it at or below the container CPU limit. |
| `AUDIO_ANALYZER_MEM_LIMIT` | `3g` | Docker memory limit | Analyzer container memory limit. `3g` is the default until staging measurements are available. |
| `AUDIO_ANALYZER_CPUS` | `2` | Docker CPU limit | Analyzer container CPU limit; keep `AUDIO_ANALYSIS_TORCH_THREADS` at or below this value. |

The analyzer has its own image, tagged by adding `-analyzer` to the API image tag. Production keeps it off unless `COMPOSE_PROFILES=audio-analyzer` is set. Its `--check` preflight loads the configured checkpoint before database migrations; logs are available with `deploy/compose.sh prod logs -f audio-analyzer`. Portainer staging includes the analyzer service directly.

> **Operations.** Turning the switch off hides the job routes and stops the sweep: queued and running jobs stay as they are until it is on again (an expired lease is then taken back). `alembic upgrade 075` **refuses** while a `library_audio_analyses` row with source `apex` exists, because it cannot invent that row's analyzer: nothing wrote such rows before, and they are only a cache, so delete them and upgrade again. `alembic downgrade 074` drops the job table, `library_audio_analyses.analyzer` and `studio_track_audio.analysis_source` (a chosen analysis goes back to automatic); stored analyses stay.

---

### Email (Resend)

Verification and password-reset emails. With `RESEND_API_KEY` empty, `LogEmailService` is used and
emails are only logged to stdout. Sending uses the Resend SDK's native `httpx` async path
(`Emails.send_async`), so a slow round-trip never blocks the event loop. The `resend` API key and
async HTTP client are process-global SDK state, set once when the service is constructed.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `RESEND_API_KEY` | `""` | `str` | Resend API key (`re_...`). Empty selects `LogEmailService`. |
| `EMAIL_FROM_ADDRESS` | `noreply@apex.ai` | `str` | Sender address. Must be a verified domain in Resend. |
| `EMAIL_SEND_TIMEOUT_SECONDS` | `10` | `int (1–60)` | Timeout for each Resend API request. A timeout surfaces as `EmailDeliveryError`; registration still succeeds and the user can resend verification. |

The sender display name is per product (the product registry's `display_name`, same as the email subject and body); only the sender *address* is global.

Send logs record the recipient's **domain** (`recipient_domain`), never the address.

---

### OAuth Sign-In (Google)

Per-product OAuth clients. Env-var names come from `ProductConfig.oauth_clients`
(`src/core/product_registry.py`). A provider is **enabled** for a product only when its `AuthMethod`
is in `allowed_auth_methods` **and** both the client id and secret are set. Otherwise
`/v1/auth/oauth/{provider}/authorize` returns 404, and `GET /v1/auth/product-info` omits the method.
Frontend contract: `docs/contracts/oauth-contract.md`.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `GOOGLE_OAUTH_CLIENT_ID_VEX` / `_SYNTHARA` | `None` | `str \| None` | Google OAuth client ID (type *Web application*) for the product. |
| `GOOGLE_OAUTH_CLIENT_SECRET_VEX` / `_SYNTHARA` | `None` | `SecretStr \| None` | Client secret for that client. Secrets/env only, and never logged. |
| `API_PUBLIC_URL_VEX` / `_SYNTHARA` | `None` | `str \| None` | Public origin of **this API** for the product (scheme+host, no path, no trailing slash), e.g. `https://api.vex.pics`. It is the only input to the `redirect_uri` `{API_PUBLIC_URL_<P>}/v1/auth/oauth/google/callback`. That value must **byte-match** the URI registered in Google Cloud. It is never derived from request headers. |
| `APP_URL_VEX` / `_SYNTHARA` | `https://vex.pics` / `https://synthara.app` | `str` | Frontend origin. The OAuth callback 302s to `{APP_URL_<P>}{OAUTH_FRONTEND_CALLBACK_PATH}#…`. Verification and password-reset email links use it too, chosen from the *user's* product (never the request). Email branding (subject/body name) is the product registry's `display_name`, not a setting. **Set it explicitly per environment** — there is no global `APP_URL` fallback (a leftover `APP_URL`/`APP_NAME` in an old env file is ignored). |
| `OAUTH_FRONTEND_CALLBACK_PATH` | `/auth/callback` | `str` | Frontend route that reads the result fragment. |
| `OAUTH_FLOW_TTL_SECONDS` | `600` | `int (60–1800)` | Lifetime of a pending authorize→callback flow (state, nonce, PKCE verifier). |
| `OAUTH_HANDOFF_TTL_SECONDS` | `60` | `int (10–300)` | Lifetime of the one-time login code redeemed at `/exchange`. |
| `OAUTH_SIGNUP_TICKET_TTL_SECONDS` | `900` | `int (60–3600)` | Lifetime of a pending signup ticket. The `apex_oauth_tx` binding cookie is re-minted at each OAuth step to the lifetime of the Redis artifact it guards: flow, login handoff, or signup ticket. |
| `OAUTH_JWKS_CACHE_TTL_SECONDS` | `3600` | `int (≥60)` | How long Google's signing keys are cached. An unknown `kid` forces one refetch, at most one per 60 s. |
| `OAUTH_HTTP_TIMEOUT_SECONDS` | `10.0` | `float (>0)` | Timeout for the token endpoint and JWKS calls. |

**Startup validation (`Settings.validate_oauth_config`):** each of these fails startup:
- A client id without its secret, or the reverse.
- A configured client without `API_PUBLIC_URL_<P>`, or with an `API_PUBLIC_URL_<P>` that isn't a bare origin.
- A configured client without `REDIS_URL`. Flow state, handoff codes and signup tickets are single-use Redis values (`GETDEL`), and the flow fails closed on Redis errors.

**Google Cloud setup (once per brand):**

1. Create a **separate GCP project per brand**. The project ID must **not** contain "apex", because users can see it on the consent screen and in account settings.
2. *APIs & Services → OAuth consent screen*:
   - User type: External.
   - App name: the product display name (`vex.pics`, `Synthara`). No "Apex" anywhere.
   - Support and developer emails: the brand's.
   - Scopes: only `openid` and `email`. Leave out `profile`, since name and picture are never imported.
   - Publish the app, which moves it from "Testing" to "In production".
3. *Credentials → Create OAuth client ID*:
   - Type: **Web application**.
   - Authorized JavaScript origins: none needed.
   - Authorized redirect URIs: `https://api.vex.pics/v1/auth/oauth/google/callback` plus the staging equivalent, e.g. `https://api.staging.vex.pics/v1/auth/oauth/google/callback`. Each must equal `{API_PUBLIC_URL_<P>}/v1/auth/oauth/google/callback` exactly.
4. Put the client ID and secret into `GOOGLE_OAUTH_CLIENT_ID_<P>` / `GOOGLE_OAUTH_CLIENT_SECRET_<P>`, and set `API_PUBLIC_URL_<P>` and `APP_URL_<P>`.
5. Restart. Startup logs `auth.oauth.provider_enabled product_id=<p> provider=google`.

---

### MCP server

Lets a user connect an MCP client (claude.ai on web and mobile, Claude Code) to their account at `{API_PUBLIC_URL_<P>}/mcp`, signing in through this API's own OAuth 2.1 server. Frontend contract: `docs/contracts/mcp-connect-contract.md`.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `MCP_ENABLED` | `false` | `bool` | The kill switch. When `false`, and for any request whose `Host` is not the configured API host of a product with the `mcp` feature, every MCP and OAuth path answers `404` and no sweep worker runs. |
| `MCP_ACCESS_TOKEN_TTL_SECONDS` | `3600` | `int (60–86400)` | Lifetime of an access token. |
| `MCP_REFRESH_TOKEN_TTL_DAYS` | `30` | `int (1–365)` | Lifetime of a refresh token; each rotation starts it again, so a client used at least this often stays connected. |
| `MCP_AUTHORIZATION_CODE_TTL_SECONDS` | `60` | `int (10–600)` | Lifetime of the single-use authorization code (Redis). |
| `MCP_AUTHORIZATION_REQUEST_TTL_SECONDS` | `600` | `int (60–3600)` | How long a request waits on the consent page (Redis). |
| `MCP_UNUSED_CLIENT_TTL_HOURS` | `24` | `int (≥1)` | A registered client that was never authorized is deleted after this long. |
| `MCP_MAX_UNUSED_CLIENTS` | `10000` | `int (≥1)` | Registration capacity backstop: when at least this many clients have never been authorized, `POST /oauth/register` returns `503` with `Retry-After: 3600` until the sweep frees capacity. |
| `MCP_REVOKED_GRANT_RETENTION_DAYS` | `30` | `int (≥1)` | A revoked grant is deleted after this long. |
| `MCP_SWEEP_INTERVAL_SECONDS` | `3600` | `int (60–86400)` | Seconds between clean-up runs (`mcp_oauth_sweep`, leader-leased; runs where workers run). |
| `MCP_CONSENT_FRONTEND_PATH` | `/connect/authorize` | `str` | Consent page path under `APP_URL_<P>`. No query or fragment. |
| `MCP_ALLOWED_ORIGINS` | `[]` | `list[str]` (JSON) | Opt-in browser origins allowed on `/mcp`, MCP metadata, `/oauth/register`, `/oauth/token` and `/oauth/revoke`. Must be bare HTTPS origins, or `http://localhost[:port]` / `http://127.0.0.1[:port]` with `DEBUG`; product CORS origins are rejected. Empty keeps the existing behavior. |

**Startup validation (`Settings.validate_mcp_config`)**, when `MCP_ENABLED` is on, fails naming the setting if:
- `API_PUBLIC_URL_<P>` is missing for any product with the `mcp` feature (today **both** `VEX` and `SYNTHARA`);
- it is not a bare `https` origin, with no path or trailing slash (`http://localhost` is allowed with `DEBUG`);
- `REDIS_URL` is unset.

Whenever `MCP_ALLOWED_ORIGINS` is non-empty (even if MCP is off), each entry must be a bare HTTPS origin, or a localhost/`127.0.0.1` HTTP origin with `DEBUG`. Entries are normalized to lowercase scheme/host with default ports removed and deduplicated. Startup rejects wildcard origins, paths, query/fragment/userinfo, non-loopback HTTP origins, and origins already admitted by product CORS.

The OAuth issuer is `API_PUBLIC_URL_<P>` and the protected resource is `{issuer}/mcp`. Neither is ever derived from request headers, so the value must be exactly what users type into their client. The reverse proxy must pass the public `Host` through unchanged. Grants and token hashes live in PostgreSQL; pending requests and codes live in Redis.

---

### Generation Defaults

Fallback values used when a generation request omits optional parameters. All can be
overridden per-request via the API.

| Variable | Default | Type | Description |
|----------|---------|------|-------------|
| `DEFAULT_STEPS` | `12` | `int` | Denoising steps for the ComfyUI sampler. More steps = slower but potentially higher quality. |
| `MAX_STEPS` | `20` | `int` | Server-side cap on steps a user may request. Prevents runaway generation times. |
| `DEFAULT_CFG` | `1.1` | `float` | Classifier-Free Guidance scale. Higher follows prompt more strictly but can over-saturate. Typical range `1.0–7.0` depending on model. |
| `DEFAULT_SAMPLER` | `euler` | `str` | ComfyUI sampler name. Common values: `euler`, `euler_ancestral`, `dpmpp_2m`, `dpmpp_sde`. Must match a sampler available in the deployed bundle. |
| `DEFAULT_SCHEDULER` | `beta` | `str` | Noise schedule. Common values: `beta`, `karras`, `normal`, `simple`. Must be compatible with the chosen sampler. |

---

## Environment-Specific Cheatsheets

### Local development (minimal `.env`)

```bash
# Only what differs from defaults
DATABASE_URL=postgresql+asyncpg://apex:apex@localhost:5432/apex
DEBUG=true
DB_ECHO=true

# Generate once and keep in your local .env — never commit this
JWT_SECRET_KEY=<output of: python -c "import secrets; print(secrets.token_urlsafe(32))">

# Omit R2_* and XAI_API_KEY — those subsystems will be disabled but the rest works
```

### Production (minimum required set)

```bash
# Auth — mandatory, no safe default
JWT_SECRET_KEY=<64-char random string>
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=15
JWT_REFRESH_TOKEN_EXPIRE_DAYS=7
JWT_ISSUER=apex-api

# Database
DATABASE_URL=postgresql+asyncpg://apex:strongpassword@db-host:5432/apex

# Storage
R2_ACCOUNT_ID=abc123...
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
R2_BUCKET_NAME=apex-user-content

# AI backends
COMFYUI_HOST=<gpu-node-ip>
XAI_API_KEY=<xai-key>                           # optional if Grok not used

# Safety
DEBUG=false
DB_ECHO=false
```
