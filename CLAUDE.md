# CLAUDE.md

## Project Overview

Apex is a Python API that orchestrates ComfyUI workflows on Vast.ai GPU nodes and cloud video providers. It serves image and video generation for two products from one codebase.

| Provider | Registry name | Mode | Models | Completion |
|---|---|---|---|---|
| Aisha (ComfyUI GPU nodes) | `aisha` | On-demand GPU session | `aisha-image`, `aisha-image-lite`, `aisha-video` | `AishaJobPoller` |
| xAI Grok | `grok` | Always-on | `grok-imagine-image`, `grok-2-image-1212`, `grok-imagine-video` | `grok_video_poller` |
| Alibaba Model Studio | `alibaba` | Always-on | `wan3.0-video` (t2v, i2v, flf2v, v2v, r2v) | `alibaba_video_poller` |

Cloud video completion is provider-neutral in `src/api/services/video_jobs/`; Grok and Wan have separate workers and leases. See `docs/contracts/wan-video-contract.md`. Product config in `src/core/product_registry.py` uses frozen dataclasses, not database rows. Aisha lives in `gearbox/aisha`; ComfyUI bundles live in `gearbox/ai-bundles`.

| Product | Slug | Domains | Audience and content |
|---|---|---|---|
| Vex | `vex` | `example.com` and subdomains | Consumer / creator; NSFW-capable |
| Synthara | `synthara` | `synthara.app` and subdomains | Enterprise; SFW only |

Resolve product per request in this order: `Origin` → `Host` → `X-Product-Id` → localhost fallback. Domain matching uses eTLD+1. Accounts and JWTs are product-scoped; a token for another product is rejected. Product definitions live in `src/core/product_registry.py`.

## Tech Stack

Python 3.13; Litestar 2.25+; msgspec for API DTOs; Pydantic Settings; SQLAlchemy 2.1+ with asyncpg; PostgreSQL 16; Alembic; Cloudflare R2 via aioboto3; httpx; LangGraph (`>=1.2,<2`) only in studio planner graphs; uv; Docker Compose; Typer and Rich for `src/cli/`.

## Code map

`src/api/` serves HTTP; `src/studio/` owns the Media Project Studio; `src/llm/` provides shared model ports; `src/integrations/` adapts providers; `src/oauth_server/` is the standalone OAuth 2.1 server; `src/core/` has shared values; `src/db/` owns persistence; `src/workers/` runs background work; `src/cli/` contains operator commands. `legal/` holds versioned legal docs; `alembic/` holds migrations. Find modules in generated `docs/MAP.md` (`make map`).

## Architecture

Routes → services → repositories → models. Routes validate and format HTTP only; services own business logic; all DB queries live in repositories, which use the injected `AsyncSession` and are never imported by routes. Never name a Litestar handler argument `query`, `headers`, `cookies`, `state`, `scope`, `socket`, or `body`; these are reserved kwargs. Use `Parameter(query=...)` to retain a wire name.

Litestar DI is configured in `src/api/dependencies/common.py`. Services receive injected dependencies; `JobRepository`, `OutputRepository`, and `UserImageRepository` are constructed inside services that need them. `BillingService` is a stateless process-wide singleton. Auth DI reads the user ID set by `auth_guard`; admin access uses `get_current_admin_user`. `lifespan` in `app.py` starts and stops services. There is one repository per aggregate (47 today; see `docs/MAP.md`).

## Invariants everywhere

- **Product scope:** every table has `product_id`; every query filters by it; handlers inject `product_config` and/or `product_id`. See `src/core/product_registry.py` and the database docs.
- **Transactions:** callers own the transaction boundary; repositories never commit or flush. Do network, provider, and LLM work before opening a DB transaction. See the database and provider docs.
- **Events:** publish strictly after commit; event publishers never raise. This applies to billing, studio runs, chat, takes, Suno, and feedback.
- **State:** use guarded `UPDATE … WHERE status = <expected> RETURNING`; zero rows means another actor moved the row. Write terminal states once.
- **Money:** reserve with the row it pays for; refund exactly once in the transaction that fails it; never charge for an orphaned provider task.
- **Provider behavior:** fail loud; never fabricate values, ETAs, or percentages. Omit unavailable fields. Use enum properties and registries, never provider-name branches in business logic.
- **Diagnostics:** log and raise IDs, counts, and codes only. Never include user text, prompts, lyrics, tokens, or credentialed URLs.
- **Deletion and paging:** held library assets cannot be deleted by any path; in-flight generation jobs cannot be deleted; pagination is keyset-only, never `OFFSET`. Library delete paths are listed in `docs/agents/library.md`.
- **Legal:** new mutating routes are legally enforced by default. Opt out only with `legal_exempt` and the pinned set in `tests/unit/security/test_legal_guard.py`.

## Conventions

1. **API schemas:** `msgspec.Struct`, `kw_only=True`, `forbid_unknown_fields=True`; use `msgspec.Meta` for constraints. Pydantic is only for `Settings` in `src/core/config.py`.
2. **Enums:** shared string enums live in `src/core/enums.py`; `LibraryAssetSource` and asset identity helpers live in `src/core/library_ref.py`.
3. **Async:** DB, HTTP, and storage operations are async.
6. **Auth:** `auth_guard` validates JWT and sets `user_id`; admin authorization uses the DI dependency `get_current_admin_user`.
7. **R2 keys:** uploads `users/{user_id}/uploads/{file_id}.{ext}`; outputs `users/{user_id}/outputs/{job_id}/{file_id}.{ext}`.
8. **Idempotency:** generation, Stripe and NowPayments top-ups, and admin balance adjustments require `Idempotency-Key`. Check first, return a cached replay or proceed, then complete after commit; fail on exception. Keys scope to `(user_id, product_id)` and default to a 24-hour TTL. Check product payment-provider support before consuming a key.
10. **Product awareness:** new routes inject `product_config` and/or `product_id`, pass product scope through calls, and add non-null `product_id VARCHAR(32)` to each new table.

## Redis

Each environment has private Redis; keys and pub/sub are mostly unnamespaced. The short-timeout auth pool (50 max) handles token revocation per authenticated request and SSE-ticket lookups. The operational pool (20 max) handles health checks and worker lease renewal with separate timeouts and retries. The SSE pool (500 max) serves `EventBus.subscribe` and health streams, holding one connection per client. Isolate subscribers so exhaustion cannot make auth fail open or leases fail closed. Limits multiply by `ASGI_WORKERS`; check Redis `maxclients`. See `src/core/redis.py`.

## Errors and logging

Handlers in `src/api/app.py` return one `ErrorEnvelope`. HTTP 4xx, billing/moderation/organization failures, provider/MCP errors, and invalid-character requests have dedicated handlers. The global catch-all is last in the exception-handler map for MRO resolution; it logs `exc_type`, path, method, and a safe traceback, returns a fixed message, and never exposes `str(exc)`. Never log `str()` of a caught broad exception or copy it into a new exception message.

- HTTP 4xx and domain errors: warning; expected idempotency conflicts: info.
- HTTP 5xx and unhandled exceptions: error with `exc_info`.
- Provider and MCP connection failures: warning with the error code only.
- U+0000 rejection: warning with path, method, and location only.

Reject U+0000 at the app boundary for JSON bodies and query/path input, before dependencies. Do not add router/controller/handler `before_request` hooks: Litestar runs only the innermost hook and could disable the check. Stored provider/error diagnostics pass through `storable_text` (remove U+0000, replace lone surrogates, truncate). Every DB engine uses `hide_parameters=True`; `format_exception_safely` withholds database values and details from tracebacks. Never redact by text pattern. Use one logging renderer (`configure_logging`); do not enable a second framework or server traceback renderer. Use dot-separated event names and structured keyword fields, e.g. `billing.insufficient_balance` and `http.invalid_character`. Never log raw exception text. `request_max_body_size` defaults to 20 MiB; storage multipart framing has a separate allowance, with a 20 MiB image/video and 80 MiB audio file cap by default.

## Style and tooling

Line length 100; Ruff (including isort) and `ruff format`; `mypy --strict src`; pyright; pytest with `asyncio_mode = "auto"`. Ruff target is Python 3.13. Use future annotations where needed, `TYPE_CHECKING` for type-only imports, Google docstrings, `X | None`, `collections.abc.Sequence` for read-only returns, dataclasses for internal values, and msgspec at API boundaries. No f-strings in log calls: use a dot-separated event name and structured keyword fields (see Errors and logging).

## Commands and gate

`make dev`, `down`, `logs`, `shell`, `db-shell`; `make migrate`, `migrate-new NAME=...`, `migrate-down`; `make test`, `test-integration`, `test-all`, `test-cov`, `lint`, `format`, `map`. Run standalone checks with `uv run --frozen`. Full gate: `ruff check`; `ruff format --check`; `mypy --strict src`; `pyright`; `pytest tests/unit`; `pytest tests/integration`; `alembic check`. Run `make map` after module docstring changes. Configuration is documented in `docs/CONFIGURATION.md` and `.env.example`; never list environment variables here. Use `make` or `deploy/compose.sh` for dev/prod Compose operations; do not run bare `docker compose` for those environments.

## Before changing code, read the area doc

| Area | Read | Also loads for |
|---|---|---|
| Tests | `tests/CLAUDE.md` | `tests/**` |
| Database and migrations | `src/db/CLAUDE.md` | `src/db/**`; migration pointer |
| Background workers | `src/workers/CLAUDE.md` | `src/workers/**` |
| Shared LLM | `src/llm/CLAUDE.md` | `src/llm/**`; configuration pointer |
| Integrations | `src/integrations/CLAUDE.md` | `src/integrations/**` |
| Suno | `src/integrations/suno/CLAUDE.md` | `src/integrations/suno/**`; API and worker pointer |
| MCP OAuth server | `src/oauth_server/CLAUDE.md` | `src/oauth_server/**` |
| MCP host and tools | `src/api/mcp/CLAUDE.md` | `src/api/mcp/**`; routes, services, sweep pointer |
| Rate limiting | `src/api/middleware/CLAUDE.md` | `src/api/middleware/**` |
| Generation validation | `src/api/services/generation/CLAUDE.md` | `src/api/services/generation/**`; model registry and route pointer |
| Legal | `src/api/services/legal/CLAUDE.md` | `src/api/services/legal/**`; docs and route pointer |
| Media ingest | `src/api/services/media_ingest/CLAUDE.md` | `src/api/services/media_ingest/**`; hash ledger pointer |
| Google sign-in | `src/api/services/oauth/CLAUDE.md` | `src/api/services/oauth/**`; OAuth route pointer |
| Payments | `src/api/services/payments/CLAUDE.md` | `src/api/services/payments/**`; billing routes pointer |
| Video jobs | `src/api/services/video_jobs/CLAUDE.md` | `src/api/services/video_jobs/**`; provider workers pointer |
| Studio core | `src/studio/CLAUDE.md` | `src/studio/**`; core routes, models, worker pointer |
| Studio audio, timelines, storyboards | `docs/agents/studio-timelines.md` | audio, timeline, and storyboard code; routes/models pointer |
| Studio chat | `src/studio/chat/CLAUDE.md` | `src/studio/chat/**`; routes, services, worker pointer |
| Studio planner | `src/studio/planner/CLAUDE.md` | `src/studio/planner/**`; run and memory routes/worker pointer |
| Studio final cut | `src/api/services/studio_final_cuts/CLAUDE.md` | `src/api/services/studio_final_cuts/**`; pure core, routes, repository, worker pointer |
| Audio analysis | `src/audio_analysis/CLAUDE.md` | `src/audio_analysis/**`; services, routes, job repository, workers pointer |
| Library | `docs/agents/library.md` | library routes, services, models, retention worker pointer |

## Maintaining these docs

- A rule true everywhere goes here. An area rule goes in that area's doc. A per-module fact goes in its docstring and reaches `docs/MAP.md`.
- A new area gets a nested `CLAUDE.md`, a routing row, and a pointer rule if its files live elsewhere.
- Never `@`-import a doc here. Never keep history or decision IDs.
- `tests/unit/test_agent_docs.py` enforces budgets and routing. After adding or re-describing a module, run `make map`.
