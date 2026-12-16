# CLAUDE.md

## Project Overview

This is the **aisha/apex** ecosystem — an AI content generation service that orchestrates ComfyUI workflows on Vast.ai GPU nodes for image and video generation.

One project lives in this repo:

| Project | Purpose | Entry point | Python |
|---------|---------|-------------|--------|
| **Apex** | Litestar REST API — accepts generation requests, manages jobs, stores content in R2 | `src/api/app.py` → `src/main.py` | 3.13 |

The GPU provisioning agent **Aisha** lives in `gearbox/aisha`; ComfyUI bundles live in `gearbox/ai-bundles`.

### Generation Providers

| Provider | `Provider` | Mode | Models | Video worker |
|----------|-----------|------|--------|--------------|
| Aisha (own ComfyUI GPU nodes) | `aisha` | on-demand (per-user GPU session) | `aisha-image`, `aisha-image-lite`, `aisha-video` | `AishaJobPoller` |
| xAI Grok | `grok` | always-on | `grok-imagine-image`, `grok-2-image-1212`, `grok-imagine-video` | `grok_video_poller` |
| Alibaba Model Studio (Wan) | `alibaba` | always-on | `wan3.0-video` (t2v, i2v, flf2v, v2v, r2v) | `alibaba_video_poller` |

Async cloud-video completion is provider-neutral (`src/api/services/video_jobs/`); Grok and Wan each run **their own** `AsyncVideoJobWorker` (separate lease, interval, semaphore and standalone process), so they poll and finalize independently. Frontend contract for Wan: `docs/contracts/wan-video-contract.md`.

### Multi-Product Architecture

The backend serves two distinct products from the same codebase:

| Product | Slug | Domains | Audience | Content |
|---------|------|---------|----------|---------|
| **vex** | `vex` | `example.com` (+ all subdomains) | Consumer / creator | Permissive — NSFW-capable |
| **Synthara** | `synthara` | `synthara.app` (+ all subdomains) | Enterprise / business | SFW only |

**Key rules:**
- Product is resolved per-request from `Origin` → `Host` → `X-Product-Id` header → localhost fallback
- Domain matching uses eTLD+1 (via `tldextract`): `staging.example.com`, `preview.example.com`, etc. all resolve to `vex` without any config change
- User accounts are **product-scoped**: same email = separate accounts per product
- JWT tokens embed `product_id` claim — tokens are rejected if product doesn't match the request
- All DB tables have a `product_id` column — queries must filter by it
- Product configuration lives in `src/core/product_registry.py` (frozen dataclasses, NOT in DB)

**Adding a new feature:** Every new route handler must inject `product_config: ProductConfig` and/or `product_id: str`, and pass them through to service/repository calls. Every new DB table must include a `product_id VARCHAR(32) NOT NULL` column.

---

## Tech Stack

- **Python 3.13** (Apex — our server, fresh runtime for API + DB)
- **Litestar 2.25+** — async web framework (NOT FastAPI)
- **msgspec** — high-performance serialization for API schemas (NOT Pydantic for DTOs)
- **Pydantic + pydantic-settings** — used ONLY for `Settings` / config loading
- **SQLAlchemy 2.1+** — async ORM with `asyncpg` driver
- **PostgreSQL 16** — database (job queue with `FOR UPDATE SKIP LOCKED`)
- **Alembic** — async migrations
- **Cloudflare R2** — object storage via `aioboto3` (S3-compatible)
- **httpx** — async HTTP client (for ComfyUI communication)
- **LangGraph** (`>=1.2,<2`) — in-memory state graphs for the studio planner only; imported solely under `src/studio/planner/graphs/` (no `langchain`, no vendor chat SDKs)
- **uv** — package manager
- **Docker Compose** — local dev and production environments
- **Typer + Rich** — operator commands in `src/cli/`

---

## Code map

- `src/api/` owns HTTP routes, schemas, middleware, security and application services.
- `src/studio/` owns the Media Project Studio domain and its pure planning/rendering logic.
- `src/llm/` provides the shared chat-model ports and adapter.
- `src/integrations/` adapts third-party APIs.
- `src/oauth_server/` owns the standalone OAuth 2.1 server.
- `src/core/` holds shared domain values and helpers.
- `src/db/` owns SQLAlchemy models, repositories and session lifecycle.
- `src/workers/` contains background processes; `src/cli/` contains operator commands.
- `legal/` contains versioned legal documents; `alembic/` contains database migrations.

To locate a module, grep `docs/MAP.md` (generated; regenerate with `make map`).

---

## Architecture Principles

### Layered Architecture

```
Routes (Controllers) → Services (Business Logic) → Repository (Data Access) → Models (DB)
         ↓                     ↓                          ↓
   msgspec Structs       Domain logic              SQLAlchemy + asyncpg
```

- **Routes** (`src/api/routes/`): Litestar `Controller` classes. Handle HTTP, validation, response formatting. No business logic.
  - ⚠️ Never name a Litestar handler argument `query`/`headers`/`cookies`/`state`/`scope`/`socket`/`body` — these are reserved kwargs; alias with `Parameter(query=...)` if the wire name must match.
- **Services** (`src/api/services/`): Business logic. Injected via Litestar DI. Services receive repositories/other services as constructor args.
- **Repository** (`src/db/repositories/`): one repository per aggregate (46 today; find them in `docs/MAP.md`). All DB queries go here. Receive `AsyncSession`. Never imported directly by routes.
- **Models** (`src/db/models/`): SQLAlchemy 2.1 declarative models using `Mapped[]` and `mapped_column()`.
- **In-flight jobs cannot be soft-deleted** (`JobRepository.soft_delete` is one conditional `UPDATE … WHERE status NOT IN (JobStatus.in_flight())` returning `SoftDeleteOutcome`; the route answers 409 `job_in_progress`). Enforced by `ck_generation_jobs_not_deleted_in_flight` (migration 054), so a lifecycle query's `is_deleted` filter can never hide a charged job. Retention only soft-deletes finished jobs.

### Dependency Injection

Litestar DI is configured in `src/api/dependencies/common.py`:

Note: `JobRepository`/`OutputRepository`/`UserImageRepository` are constructed directly inside the services that need them (not DI-provided) — only the `AsyncSession` itself is injected.

`BillingService` is a single process-wide singleton (`ServiceContainer.billing_service`, built once in `init_services()`): it is stateless and side-effect-free w.r.t. real-time events (a pure event-builder — see the Billing section), so nothing prevents sharing one instance across all callers.

Controller-scoped dependencies (in `src/api/dependencies/auth.py`):
- `get_current_user_id` — extracts UUID from `request.state` (set by `auth_guard`)
- `get_current_admin_user` — loads User via `UserRepository`, verifies `is_admin` flag

Lifecycle: `lifespan` context manager in `app.py` calls `init_services()` / `shutdown_services()`.

### Key Conventions

1. **msgspec for API schemas, Pydantic only for Settings**
   - All request/response DTOs are `msgspec.Struct` with `kw_only=True`
   - Use `msgspec.Meta` for validation constraints: `Annotated[int, msgspec.Meta(ge=1, le=20)]`
   - Use `forbid_unknown_fields=True` on request structs
   - Pydantic is exclusively for `Settings(BaseSettings)` in `src/core/config.py`

2. **Enums in `src/core/enums.py`** — all `str, Enum` for JSON compatibility:
   - `ModelType`, `GenerationType` (t2i, i2i, t2v, i2v, flf2v, v2v, r2v), `JobStatus`, `AspectRatio`
   - `TransactionType` (debit, credit, refund, admin_adjust), `AccountType`, `PaymentStatus`, `SubscriptionTier`
   - `Product` (vex, synthara)
   - `OutputMediaType` (image, video), `LibraryBadge` (image, prompt), `LibraryGroupSourceType` (upload, output)
   - `LibrarySort` (newest, oldest, expiring_soon) — `LibraryAssetSource` (upload, output) lives in `src/core/library_ref.py`, not `enums.py`, since it's paired with the pure `AssetRef`/`parse_asset_ref` identity helpers there

3. **Async everywhere** — all DB, HTTP, and storage operations are async.

6. **Authentication pattern** — `auth_guard` validates JWT and sets `user_id` in connection state. Admin authorization uses a DI dependency (`get_current_admin_user`) instead of a guard, so it uses the request-scoped session and repository layer.

7. **R2 storage keys** follow the pattern:
   - Uploads: `users/{user_id}/uploads/{file_id}.{ext}`
   - Outputs: `users/{user_id}/outputs/{job_id}/{file_id}.{ext}`

8. **Idempotency pattern** — three mutation endpoints require `Idempotency-Key` header:
   - `POST /v1/generate/`, `POST /v1/billing/topup/stripe`, `POST /v1/billing/topup/nowpayments`, `POST /v1/admin/accounts/{id}/adjust`
   - Implementation: `src/api/services/idempotency.py` (service), `src/db/repositories/idempotency.py` (repo), `src/db/models/idempotency.py` (model)
   - Pattern: call `idempotency_service.check()` first → if `IdempotencyReplayResult` return cached → else proceed → call `complete()` after commit, `fail()` on exception
   - Keys are scoped to `(user_id, product_id)`, TTL 24h (configurable via `IDEMPOTENCY_KEY_TTL_HOURS`)
   - Top-up endpoints also enforce a per-product payment-provider guard (`ProductConfig.supports_payment_provider()`) **before** `idempotency_service.check()`, so a 403-rejected request never consumes the idempotency key.

10. **Product-awareness in new code** — when adding new routes/services:
   - Inject `product_config: ProductConfig` and/or `product_id: str` via Litestar DI
   - Pass `product_id` to all repository and service calls
   - Every new DB model must have `product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)`
   - Every new DB table in migrations must include `sa.Column("product_id", sa.String(32), nullable=False)`

---

## Common Commands

Configuration: `docs/CONFIGURATION.md` and `.env.example` are canonical; never list env vars here.

```bash
# Development
make dev                          # Start dev env (docker compose + hot reload)
make down                         # Stop containers
make logs                         # Follow logs
make shell                        # Shell into API container
make db-shell                     # psql into PostgreSQL

# Database
make migrate                      # Run alembic upgrade head
make migrate-new NAME=add_x       # Auto-generate migration
make migrate-down                 # Downgrade one step

# Testing & Quality
make test                         # pytest -v
make test-cov                     # pytest with coverage
make test-integration             # run DB integration tests in a docker container: pytest tests/integration/ -v --tb=short
make test-all                     # run full test suit in a docker container: DB integration + unit + coverage
make lint                         # linters check (ruff, mypy, pyright) + format check
make format                       # ruff format
```

---

## Background Workers

- **Redis deployment invariant**: every environment (development, staging, production) runs its own Redis container; there is no shared Redis today and none is planned. This is why the lease/keyspace namespacing above is defensive rather than load-bearing — see `src/core/redis.py`'s module docstring. Do not consolidate environments onto one Redis instance; keys and pub/sub channels are deliberately unnamespaced outside the lease prefix.
- **Two Redis connection pools** (`src/core/redis.py`): the default pool (`init_redis_pool`/`get_redis_client`, bound by `Settings.redis_max_connections`, default 50) serves only short-lived operations — token revocation, worker leases, SSE ticket lookups. The SSE pool (`init_sse_redis_pool`/`get_sse_redis_client`, bound by `Settings.redis_sse_max_connections`, default 500) is dedicated to `EventBus.subscribe`, which holds one connection per connected SSE client for the life of the stream. They're isolated because redis-py raises `ConnectionError` (a `RedisError`) on pool exhaustion rather than blocking — a shared pool exhausted by SSE load would push `TokenRevocationService.is_revoked` into its fail-open branch (silently accepting revoked JWTs) and `LeaderLease` into its fail-closed branch (stalling every worker). Both pool bounds multiply by `ASGI_WORKERS` per host — check against Redis `maxclients` before raising either. `init_redis_pool`/`init_sse_redis_pool` are idempotent for a repeat call with the same URL and raise on a repeat call with a different URL (re-initializing would silently orphan the previous pool's connections).
## Code Style & Tooling

- **Line length**: 100
- **Linter**: `ruff` (E, W, F, I, B, C4, UP, ARG, SIM, S, ISC, PIE, RET, ASYNC, DTZ, RUF, LOG, G, TRY, T20, TID, PLE, PLW, FA, PGH, TC, FLY, ANN)
- **Formatter**: `ruff format`
- **Type checker**: `mypy --strict` (no SQLAlchemy plugin; 2.1 types natively)
- **Test runner**: `pytest` with `asyncio_mode = "auto"`
- **Import order**: `ruff` isort with `known-first-party = ["src"]`
- **Ruff target**: `py313

### Style Rules

- Use `from __future__ import annotations` in modules with forward refs
- Use `TYPE_CHECKING` guard for import-only types
- Docstrings: Google style with Args/Returns/Raises sections
- Prefer `X | None` over `Optional[X]`
- Use `Sequence` from `collections.abc` for read-only collection returns
- Prefer `dataclass` for internal value objects, `msgspec.Struct` for API boundaries
- No f-strings in log calls: a dot-separated event name plus structured keyword fields (see Log event naming).

---

## Exception Handling & Logging

All exception handlers live in `src/api/app.py` and produce a unified `ErrorEnvelope` response.

**A new log site needs nothing special: `exc_info=` is safe** (see "U+0000 and SQL parameters"). `error=str(exc)` on an exception that may be a database error is not, so never log `str()` of a caught broad exception, and never copy it into a new exception's message, which is rendered like any other.

### Logging severity by handler type

| Handler | Log level | Rationale |
|---------|-----------|-----------|
| `http_exception_handler` — 4xx | `logger.warning` | Expected client errors, tracked for pattern analysis |
| `http_exception_handler` — 5xx | `logger.error` with `exc_info=` | Server errors, needs investigation |
| Billing / moderation / org handlers | `logger.warning` | Domain errors, expected in normal operation |
| `nul_character_handler` | `logger.warning` | A client bug; path, method and location only |
| `external_provider_error_handler` | `logger.warning` | A connected account's failure (`ExternalProviderError`, every `suno_*` code): the code only; adds `Retry-After` |
| `mcp_connect_error_handler` | `logger.warning` | `mcp_request_not_found` / `mcp_connection_not_found`: the code only |
| `idempotency_conflict_handler` | `logger.info` | Normal race condition, not an error |
| `global_exception_handler` | `logger.error` with `exc_info=` | Fully unhandled exception, always critical |

### Global catch-all

`global_exception_handler` is registered as `Exception: global_exception_handler` (last in the `exception_handlers` dict — must stay last due to MRO resolution). It:
- Returns a hardcoded `"An unexpected error occurred."` message — never leaks `str(exc)` to the client
- Logs `exc_type`, `path`, `method`, and full traceback via `exc_info=exc`

### U+0000 and SQL parameters

PostgreSQL cannot store U+0000 (`text`, `varchar` or `jsonb`), and a failing statement's exception ends up in the error log.

- **The API refuses U+0000 at the boundary:** `400 invalid_character` (`detail.location` = `body` | `query` | `path`), logged `http.invalid_character` with path, method and location only. One app-level `before_request`, `refuse_nul_characters` (`src/api/security/nul_characters.py`), covers every route; it runs after guards and before dependencies. A JSON body is checked on its raw bytes whenever Litestar would JSON-decode it (a handler's `data` argument is decoded **whatever the Content-Type**) or the Content-Type is JSON; multipart and other bodies are not scanned. **Never declare a `before_request` on a router, controller or handler:** Litestar runs only the innermost one, so it would switch the check off (a test pins every route, and pins the storage upload as the only form handler).
- **Provider and exception text bound for `generation_jobs` goes through `storable_text(value, limit)`** (`src/api/services/job_state_transition.py`): no request check or studio walker ever sees it, and a U+0000 or a lone surrogate would fail the guarded `UPDATE` and roll back the refund with it, leaving a charged job in flight. It drops U+0000, turns a lone surrogate into `?`, then truncates. Diagnostics only, never content.
- **Every engine sets `hide_parameters=True`** (`DatabaseManager`, `alembic/env.py`; a test finds every construction site), which keeps parameters out of SQLAlchemy's own message. That alone does not keep values out of a traceback: PostgreSQL reports them itself (`DETAIL:  Failing row contains (...)`, `Key (...)=(...) already exists`, a primary message that quotes its input) and asyncpg quotes a parameter it cannot encode.
- **Every logged traceback shows a database exception as its class and identifiers only** (`format_exception_safely`, `src/core/exception_format.py`: `sqlstate` and the constraint / table / column / schema / data type names, plus a `StatementError`'s statement), so neither parameters nor `DETAIL` reach a log through one. A database exception is a `StatementError` (so every `DBAPIError`), a `PendingRollbackError` (its message repeats the failure's) or anything from an `asyncpg` module; whatever one was raised from is withheld with it (a codec's `ValueError` quotes the parameter). The rule goes by type: **never redact by a pattern over the text.** Frames are shown, frame locals never, in either `LOG_FORMAT`. `configure_logging` is the one renderer, so nothing may set up a second: `create_app()` passes `logging_config=None` (Litestar's default prints plain tracebacks in debug mode through a handler of its own), Granian runs with `log_enabled=False`, and a CLI command that logs a traceback calls `configure_logging` (tests pin all three). This covers logging, not a process that dies on an uncaught exception: Python itself prints that one, as in a failing `alembic upgrade`.

### Log event naming

Dot-separated, structured fields as kwargs — no f-strings:
- `"http.error"` — HTTP exceptions
- `"billing.insufficient_balance"`, `"billing.account_not_found"`, etc. — billing domain
- `"moderation.rejected"` — moderation errors
- `"payment.verification_failed"` — payment verification
- `"organization.permission_denied"`, `"organization.balance_nonzero"` — org errors
- `"idempotency.conflict"` — idempotency key collision
- `"unhandled_exception"` — global catch-all
- `"http.invalid_character"` — a request carried U+0000 (a client bug)

### Request body size limit

`create_app()` sets the app-wide `request_max_body_size` to `settings.max_upload_size_bytes` (the `MAX_UPLOAD_SIZE_MB` limit, 20 MiB by default), so other routes do not inherit the larger audio allowance. The root storage `Router` sets its own `request_max_body_size` to `settings.upload_request_max_body_bytes`: the larger per-file cap plus 1 MiB for multipart framing. `POST /v1/storage/upload` enforces the limit of the **declared** kind (`upload_size_limit_bytes`: 20 MiB for images and videos, 80 MiB for audio by default) and answers `400 file_too_large` when that file limit is exceeded.

---

## Docker

```bash
# Dev (hot reload, exposed DB port)
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d

# Production
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d

# Build image
docker build -t apex-api:latest .
```

- Multi-stage Dockerfile: builder (uv + deps) → runtime (slim)
- Non-root `appuser` in production
- Health check on `/health/live` (liveness probe)
- **No JSON (no `{` / `}`) in a compose default.** Older Compose releases (seen on 2.17; fixed by 2.24) end `${VAR:-{}}` at the first `}` and append a stray `}` to a *set* value (staging failed to boot on `LLM_MODELS`). Pass a JSON setting as `${VAR:-}` and annotate its `Settings` field with `JsonFromEnv` (`src/core/config.py`): blank means the field's default. A default that is exactly another reference (`${A:-${B:-x}}`) is fine on 2.17; text around a nested reference is not (2.17 cannot parse `docker-compose.yml`'s `REDIS_URL` default — the Portainer stack, which staging runs, has none). `tests/unit/test_compose_studio_env.py` enforces this for every compose file.
- `PYTHONPATH=/app` in container

## Before you change code in an area, read its doc

| Area | Read | It loads by itself when you open |
|---|---|---|
| Tests | `tests/CLAUDE.md` | `tests/**` |
| Database and migrations | `src/db/CLAUDE.md` | `src/db/**`; pointer: migrations |
| Background workers | `src/workers/CLAUDE.md` | `src/workers/**` |
| Shared LLM layer | `src/llm/CLAUDE.md` | `src/llm/**`; pointer: shared LLM configuration |
| Third-party integrations | `src/integrations/CLAUDE.md` | `src/integrations/**` |
| Suno integration | `src/integrations/suno/CLAUDE.md` | `src/integrations/suno/**`; pointer: Suno API services and worker |
| MCP OAuth server | `src/oauth_server/CLAUDE.md` | `src/oauth_server/**` |
| MCP host and tools | `src/api/mcp/CLAUDE.md` | `src/api/mcp/**`; pointer: MCP routes, services and sweep |
| Rate limiting middleware | `src/api/middleware/CLAUDE.md` | `src/api/middleware/**` |
| Generation validation and pricing | `src/api/services/generation/CLAUDE.md` | `src/api/services/generation/**`; pointer: model registry and route |
| Legal documents and acceptance | `src/api/services/legal/CLAUDE.md` | `src/api/services/legal/**`; pointer: legal documents and route |
| Media ingest and PDQ | `src/api/services/media_ingest/CLAUDE.md` | `src/api/services/media_ingest/**`; pointer: media hash ledger |
| Google OAuth sign-in | `src/api/services/oauth/CLAUDE.md` | `src/api/services/oauth/**`; pointer: OAuth route |
| Payments, top-ups, and NowPayments | `src/api/services/payments/CLAUDE.md` | `src/api/services/payments/**`; pointer: billing services and routes |
| Asynchronous video jobs | `src/api/services/video_jobs/CLAUDE.md` | `src/api/services/video_jobs/**`; pointer: provider workers |
| Studio core | `src/studio/CLAUDE.md` | `src/studio/**`; pointer: project, cast, and take routes/models plus take worker |
| Studio audio, timelines, and storyboards | `docs/agents/studio-timelines.md` | track audio, timeline, and storyboard modules; pointer: API routes, models, and repositories |
| Studio chat | `src/studio/chat/CLAUDE.md` | `src/studio/chat/**`; pointer: chat routes, services, and worker |
| Studio planner runs and artist memories | `src/studio/planner/CLAUDE.md` | `src/studio/planner/**`; pointer: run and memory routes and worker |
| Library identity, holds, and retention | `docs/agents/library.md` | pointer: library services, models, routes, and retention worker |
