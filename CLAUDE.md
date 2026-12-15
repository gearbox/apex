# CLAUDE.md

## Project Overview

This is the **aisha/apex** ecosystem — an AI content generation service that orchestrates ComfyUI workflows on Vast.ai GPU nodes for image and video generation.

One project lives in this repo:

| Project | Purpose | Entry point | Python |
|---------|---------|-------------|--------|
| **Apex** | Litestar REST API — accepts generation requests, manages jobs, stores content in R2 | `src/api/app.py` → `src/main.py` | 3.13 |

**Aisha** lives in its own separate repo (`gearbox/apex`).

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
- **Litestar 2.5+** — async web framework (NOT FastAPI)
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
- **Typer + Rich** — CLI framework (aisha)

---

## Project Structure

```
├── src/
│   ├── api/
│   │   ├── app.py              # Litestar app factory (create_app)
│   │   ├── cors.py             # CORS policy (origins, allowed and exposed headers); create_app and tests share it
│   │   ├── dependencies/       # DI providers
│   │   │   ├── common.py       # Singleton lifecycle + service container
│   │   │   ├── auth.py         # Auth dependencies (user_id, admin_user)
│   │   │   └── mcp.py          # MCP / OAuth server wiring (per-request AuthorizationServer, McpTokenVerifier)
│   │   ├── middleware/
│   │   │   └── product.py      # ProductMiddleware — resolves product per-request
│   │   ├── routes/             # Litestar Controllers
│   │   │   ├── health.py       # HealthController: GET /health/live, /health/ready
│   │   │   │                   # AdminHealthController: GET /v1/admin/health/
│   │   │   │                   #   GET /v1/admin/health/stream (SSE), GET /v1/admin/health/history
│   │   │   ├── content.py      # ContentProxyController: GET /v1/content/outputs/{id}, /uploads/{id},
│   │   │   │                   #   /feedback/{report_id} (admin-only, no-store, audit-logged)
│   │   │   ├── storage.py      # StorageController: POST /v1/storage/upload (incl. client-captured frame lineage), GET /stats
│   │   │   ├── library.py      # LibraryController: GET /v1/library/, /assets/{asset_ref}[/lineage],
│   │   │   │                   #   /groups/{job_id}; PATCH/PUT/DELETE favorite/delete; POST assets/bulk
│   │   │   ├── library_project.py  # LibraryProjectController: CRUD /v1/library/projects
│   │   │   ├── studio_artists.py   # StudioArtistController: /v1/studio/artists (gated by studio_feature_guard)
│   │   │   ├── studio_memories.py  # StudioMemoryController: /v1/studio/artists/{id}/memories, /v1/studio/memories/{id} (artist memories; studio guards)
│   │   │   ├── studio_chat.py      # StudioChatController: /v1/studio/artists/{id}/chats, /chats/{id}[/messages], /chat-messages/{id}[/memory-draft], /memory-drafts/{id} (studio + STUDIO_CHAT_ENABLED guards)
│   │   │   ├── studio_cast.py      # StudioCastController: /v1/studio/cast[/{id}[/references[/order|/{ref}]|/looks[/{look}]]] (studio guards)
│   │   │   ├── studio_track_audio.py  # StudioTrackAudioController: /v1/studio/tracks/{id}/audio, /v1/studio/audio/{id} (track audio versions; studio guards)
│   │   │   ├── studio_timelines.py    # StudioTimelineController: /v1/studio/audio/{id}/timelines, /current-timeline, /v1/studio/timelines/{id}[/exports/{lrc|srt}] (studio guards)
│   │   │   ├── studio_projects.py  # StudioProjectController: /v1/studio/projects[/{id}/tracks[/order]]
│   │   │   ├── integrations_suno.py   # SunoIntegrationController (/v1/integrations/suno: authorize, callback, status, disconnect, songs and song text/options) + SunoImportController (/v1/studio/.../imports/suno-song, /audio/{id}/timelines/imports/suno, /audio/{id}/artwork/imports/suno); studio + SUNO_LINK_ENABLED guards; SunoAccountController (/v1/integrations/suno/account, /voices; + SUNO_GENERATION_ENABLED)
│   │   │   ├── studio_suno_generations.py  # StudioSunoGenerationController: /v1/studio/tracks/{id}/suno-generations, /suno-generations/{id}, /suno-songs/{id}[/keep] (studio + generation guards)
│   │   │   ├── suno_import_response.py     # answer_song_import / IMPORT_RESPONSES: the one HTTP answer of the song import and of keeping a generated song
│   │   │   ├── studio_tracks.py    # StudioTrackController: /v1/studio/tracks, /versions, /current, /exports/suno, /imports/suno
│   │   │   ├── studio_runs.py      # StudioRunController: /v1/studio/tracks/{id}/runs, /runs/{id}[/cancel] (studio + STUDIO_RUNS_ENABLED guards)
│   │   │   ├── studio_takes.py     # StudioTakeController (S4b): /v1/studio/storyboards/{id}/takes[/quote] + /shots, /takes/{id}, /audio/{id}/shots/{shot}/pick (studio guards; no separate switch)
│   │   │   ├── library_tag.py      # LibraryTagController: CRUD /v1/library/tags
│   │   │   ├── mcp_oauth.py        # McpOAuthController: the two discovery documents, /oauth/register|authorize|token|revoke
│   │   │   ├── mcp_connect.py      # McpConnectController: /v1/mcp/authorization-requests/{id}[/decision], /connections
│   │   │   ├── oauth.py        # OAuthController: GET /v1/auth/oauth/{provider}/authorize|callback;
│   │   │   │                   #   POST /exchange, /signup-info, /complete-signup (unguarded)
│   │   │   ├── legal.py        # LegalController: GET /v1/legal/documents/{doc_type}, /current (public);
│   │   │   │                   #   GET /status, POST /acceptances (auth; acceptances is legal-exempt)
│   │   │   ├── feedback.py     # FeedbackController: POST /v1/feedback (legal-exempt, IP rate-limited;
│   │   │   │                   #   commits, then publishes ops.feedback.submitted — IDs only)
│   │   │   ├── admin_feedback.py  # AdminFeedbackController: GET /v1/admin/feedback[/{id}], PATCH /{id}
│   │   │   │                   #   (product-scoped triage: open → in_progress → resolved | dismissed)
│   │   │   └── push.py         # PushController: GET /v1/push/vapid-public-key
│   │   │                       #   POST/DELETE /v1/push/subscriptions
│   │   ├── mcp/                # /mcp: plugin.py (litestar-mcp), guard.py (bearer), principal.py, tools/ (MCP_TOOL_HANDLERS)
│   │   ├── schemas/            # msgspec.Struct request/response DTOs
│   │   │   ├── library.py      # LibraryAssetItem/Detail/Patch, LibraryGroupDetail, LibraryLineageGraph,
│   │   │   │                   #   LibraryProject*, LibraryTag*, BulkOperation (tagged union)
│   │   │   ├── legal.py        # LegalDocumentResponse/Meta, LegalCurrentResponse, LegalStatusResponse,
│   │   │   │                   #   LegalAcceptanceRequest (AcceptedDocument lives in services/legal/acceptance.py)
│   │   │   ├── feedback.py     # FeedbackCreate, FeedbackCreated, FeedbackReportAdmin, FeedbackAdminPatch
│   │   │   └── push.py         # PushSubscriptionRequest/Response, PushNotificationPayload (wire contract)
│   │   ├── security/           # Guards, JWT, password hashing
│   │   │   ├── guards.py       # auth_guard, optional_auth_guard (validates product_id JWT claim)
│   │   │   ├── jwt.py          # JWTService, token encode/decode (embeds product_id claim)
│   │   │   ├── mcp.py          # McpEndpoints (every MCP / OAuth URL), mcp_feature_guard (404 off or wrong Host)
│   │   │   └── password.py     # PasswordService (argon2id)
│   │   └── services/           # Business logic layer
│   │       ├── age_verification.py  # Age gate enforcement (CHECKBOX, DATE_OF_BIRTH)
│   │       ├── comfyui_client.py
│   │       ├── content_proxy.py     # ContentProxyService — ownership check + R2 streaming; delete_content()
│   │       ├── content_retention.py # ContentRetentionService — sweeps expired outputs/uploads (DB-first, R2 best-effort);
│   │       │                        #   skips held assets (library_asset_holds); also purges orphaned library_asset_metadata/library_asset_tags rows
│   │       ├── library.py           # LibraryService — unified grid/detail, favorites, patch, bulk ops, lineage graph
│   │       ├── library_capabilities.py  # resolve_library_actions() — pure, table-driven available_actions resolver
│   │       ├── library_holds.py     # AssetHoldService (hold / release / held_refs / holder_counts / hold_refs), AssetHolder, AssetHeldError —
│   │       │                        #   the library-owned pin mechanism; any context may hold an asset (D12: the holder is an opaque (kind, id))
│   │       ├── library_media.py     # build_media_object() — the ONE builder of a library asset's MediaObject (library + studio cast + track audio)
│   │       ├── media_ingest/        # prepare_image / prepare_video / prepare_audio (audio.py: probe policy, remux options, overview + 20 ms detail peaks), profile_log.py; imports no src.studio
│   │       ├── library_project.py   # LibraryProjectService — project CRUD (one project per asset)
│   │       ├── library_project_guards.py  # ProjectDeletionGuard / ProjectDeletionHook ports + ProjectDeletionBlocker (library-owned; D12)
│   │       ├── library_tag.py       # LibraryTagService — tag CRUD (many-to-many asset tagging)
│   │       ├── health/         # Health check system (Phase 4)
│   │       │   ├── base.py     # HealthChecker protocol, ComponentHealth dataclass
│   │       │   ├── registry.py # HealthCheckRegistry — concurrent execution with timeout
│   │       │   ├── service.py  # HealthService — readiness() / detailed() / check_all_and_build() / persist_snapshot()
│   │       │   ├── worker.py   # HealthSnapshotWorker — periodic checks → DB + Redis publish; leader lock (TTL = max(2x interval, 90s))
│   │       │   ├── stream.py   # health_sse_generator — SSE event generator (Redis Pub/Sub or polling fallback)
│   │       │   ├── history.py  # parse_history_params — history query parsing + ISO 8601 datetime validation (400 on bad input)
│   │       │   └── checkers/
│   │       │       ├── infrastructure.py  # PostgresChecker, RedisChecker, R2Checker
│   │       │       ├── cloud_provider.py  # CloudProviderChecker (ABC), GrokChecker
│   │       │       ├── platform_api.py    # VastAIChecker
│   │       │       └── gpu_session.py     # GpuSessionReconciler — probes active sessions, marks stale
│   │       ├── video_jobs/     # Provider-neutral async-video completion (Grok + Wan)
│   │       │   ├── receipts.py      # AcceptedTaskReceipts (record on a dedicated pool, claim under the request lock),
│   │       │   │                    #   record_acceptance(), cancel_orphan_immediately(), build_accepted_task_receipts()
│   │       │   ├── reconciler.py    # AcceptedTaskReconciler(+Worker) — observe, then cancel/absorb orphans; never bills
│   │       │   ├── outcome.py       # RemoteVideoResult, VideoPollOutcome
│   │       │   ├── protocol.py      # AsyncVideoJobService (provider, transient_poll_errors, running_progress_pct)
│   │       │   ├── materializer.py  # RemoteVideoMaterializer — finalization claim, R2 materialization, attempt reconciliation
│   │       │   ├── errors.py        # ProviderOutputUnavailableError — permanent 4xx on a result URL → settled as OUTPUT_NOT_DELIVERED on the first poll (5xx/408/425/429/transport keep retrying)
│   │       │   ├── worker.py        # AsyncVideoJobWorker(PeriodicWorker) — ONE instance per provider
│   │       │   ├── settlement.py / transition.py / download.py  # shared settle fn, transition factory, credential-free download client
│   │       │   └── cli.py           # run_video_worker() — shared standalone-process body
│   │       ├── model_studio/   # Alibaba Model Studio (DashScope): client.py (create/get task), failure_classifier.py
│   │       │                   #   (structured codes only), wan_payload.py (pure body builder), wan_job_service.py
│   │       ├── session_termination.py  # SessionTerminationService — terminate_all(): lock user, revoke refresh tokens,
│   │       │                        #   bulk access-token epoch, ops report, push cleanup (never commits; reset_password + OAuth claim)
│   │       ├── job_manager.py
│   │       ├── workflow_service.py
│   │       ├── user_content.py
│   │       ├── external_accounts/  # Connected third-party accounts (generic): crypto.py (TokenCipher, AES-256-GCM key ring),
│   │       │                       #   service.py (ExternalAccountService: link/status/unlink/refresh/call_with_token;
│   │       │                       #   ExternalAccountClosure for account closure), errors.py ({provider}_not_connected / _reauth_required)
│   │       ├── suno_link.py    # SunoLinkService — the connect flow (PKCE + single-use Redis state bound by cookie); never raises at the callback
│   │       ├── suno_import.py  # SunoSongImportService — the one Suno song import pipeline (also behind keeping a generated song; DocumentsSource says which documents the audio links); one of the five modules importing both src.integrations.suno and src.studio
│   │       ├── suno_cover.py  # SunoCoverImportService — imports a Suno cover to the library; route commits quota + upload, then artwork in a second transaction; fifth module joining Suno and Studio
│   │       ├── suno_account.py # SunoAccountService — pass-through credits, plan and voices (never stored)
│   │       ├── studio_takes/   # Shot takes (S4b): request.py (StudioTakeService: quote, queue, shots read, pick, show in library, delete; never calls the provider), submitter.py (StudioTakeSubmitter: the worker's claim + send through GenerationService), views.py (a take read through its job), events.py (studio.take.updated); the one package joining the studio to GenerationService / holds / the library delete
│   │       ├── suno_generation/  # Suno generation: payload.py (the frozen body), submit.py (accept / dismiss; no Suno import), queries.py (reads; no Suno import), processor.py (the worker's submit + poll), keep.py (keep through the import)
│   │       ├── suno_library.py # SunoLibraryService — pass-through library page (never stored; has_lyrics, never lyrics)
│   │       ├── billing.py      # BillingService (token ledger, account preference)
│   │       ├── pricing.py      # PricingService (cost catalog)
│   │       ├── payment.py      # PaymentService (per-product Stripe/NowPayments keys)
│   │       ├── organization.py # OrganizationService (teams; requires "organizations" feature flag)
│   │       ├── moderation.py   # Provider-specific moderation detectors
│   │       ├── feedback.py     # FeedbackService — submit (ownership-checked context, commit-free),
│   │       │                   #   publish_submitted (post-commit), admin list/get/update (FOR UPDATE)
│   │       ├── push.py         # PushService — upsert/delete/send; WebPushSender protocol + PywebpushSender
│   │       ├── push_mapping.py # map_event_to_notification() — pure EventEnvelope -> PushNotificationPayload | None
│   │       ├── mcp/            # Redis pending / code stores, consent + connections, known_clients, catalog (the tools' read side), revocation
│   │       ├── legal/          # Versioned legal documents + acceptance (see Key Convention 14)
│   │       │   ├── registry.py # LegalDocumentRegistry — immutable, loaded from legal/ at startup; current/required
│   │       │   │               #   resolution, required_digest() (the `lgl` JWT claim)
│   │       │   ├── acceptance.py  # LegalAcceptanceService — validate_submission, record_acceptances,
│   │       │   │               #   record_consent_withdrawal, satisfied_digest, status; AcceptedDocument, RequestContext
│   │       │   └── errors.py   # LegalRegistryError (startup), 404/409/422/428 domain errors
│   │       └── storage/        # R2 storage (r2.py, schemas.py); r2.py has stream_object() context manager
│   ├── cli/                    # operator commands: manage_admin.py, backfill_thumbnails.py, backfill_audio_peaks.py (S3a detail peaks), …
│   ├── core/
│   │   ├── config.py           # Settings (pydantic-settings); per-product Stripe/NowPayments keys
│   │   ├── enums.py            # ModelType, JobStatus, AspectRatio, Product, LibrarySort, LibraryBadge, etc.
│   │   ├── product.py          # ProductConfig frozen dataclass + policy enums
│   │   ├── product_registry.py # VEX_CONFIG, SYNTHARA_CONFIG, resolve_product_by_domain()
│   │   ├── library_ref.py      # AssetRef, LibraryAssetSource, parse_asset_ref()/format_asset_ref() —
│   │   │                       #   pure typed identity for "upload:<uuid>" / "output:<uuid>"
│   │   ├── logging.py          # configure_logging — the ONE logging setup (JSON / console)
│   │   ├── exception_format.py # format_exception_safely — the ONE traceback renderer: no database text, no frame locals
│   │   ├── library_limits.py   # MAX_TAGS_PER_ASSET (shared bound) + PINNED_EXPIRY (a held asset's effective expiry)
│   │   ├── media_limits.py     # AUDIO_MAX_SECONDS / AUDIO_MAX_MS: the one audio duration cap, shared by media ingest and the studio's timeline bounds
│   │   ├── external_providers.py  # TokenSet, ProviderInvalidGrant/UnauthorizedError, ExternalProviderError (ONE handler in app.py)
│   │   ├── host_suffixes.py    # parse_host_suffixes / is_host_suffix / host_matches_suffixes — the host allow-lists' one parser
│   │   ├── suno_scopes.py      # SUNO_SPEND_SCOPE ("credits:spend"), asked for only by `authorize {generate: true}`
│   │   ├── llm_models.py       # LlmModelEntry (LLM_MODELS entry), parse_model_entries / validate_model_entries / validate_model_keys — no env, no I/O, no consumer names
│   │   └── llm_tracing.py      # force_tracing_off(): pins LANGSMITH_TRACING / LANGCHAIN_TRACING_V2 to false, refuses truthy
│   ├── oauth_server/           # Generic OAuth 2.1 server for public clients (Key Convention 20): stdlib, msgspec, structlog only; ports.py is the host boundary
│   ├── llm/                    # Shared chat-LLM layer (see Key Convention 18): imports only stdlib, httpx, msgspec, structlog, pydantic and src.core — never src.studio / api / db / workers
│   │   ├── port.py             # StructuredLlmPort, LlmMessage / LlmUsage / LlmResult, LlmError family (LlmOutputInvalid / LlmOutputTruncated carry token usage, never text)
│   │   ├── strict_schema.py    # to_strict_schema (msgspec Struct → strict JSON schema)
│   │   ├── openai_compatible.py  # the ONE chat-completions adapter (no vendor name, no model id; logs `llm.call` metadata only)
│   │   ├── registry.py         # LlmModelRegistry: entries, API keys by env-var NAME, default_key — no per-consumer routing
│   │   └── factory.py          # LlmClientFactory: one adapter per registry key on the shared HTTP client
│   ├── integrations/           # Third-party APIs (Key Convention 19): imports only stdlib, httpx, msgspec, structlog, cryptography and src.core
│   │   ├── mcp/                # Generic MCP transport and JSON-RPC wire types; no Suno behavior
│   │   └── suno/               # port.py (REST and creation ports + values), wire.py (strict REST and creation Structs), http_client.py (REST /v0 reads, imports and downloads), mcp_creation.py (audio-create only), refusals.py (shared REST/MCP refusal mapping), oauth.py (SunoOAuthClient), download.py (credential-free fetcher), transport.py (no-cookie clients), errors.py (SunoError family)
│   ├── studio/                 # Media Project Studio bounded context (see Key Convention 17)
│   │   ├── documents.py        # PlanDocument (schema v2) / LyricsDocument (v1) msgspec Structs, decode_stored, CURRENT_SCHEMA_VERSION
│   │   ├── timeline.py         # PURE realized timelines (S3a): TimelineDocument Structs (omit_defaults), validate_timeline, is_complete, timeline_hash
│   │   ├── validation.py       # pure normalize_plan / normalize_lyrics / check_pair_compatible / content_hash
│   │   ├── section_names.py    # ONE vocabulary of section names: ALIASES, resolve_kind, split_header, is_header_text, default_labels (renderer + validators + importer)
│   │   ├── tempo.py            # tempo_of / tempo_token / TEMPO_MIN..MAX: the ONE definition of a tempo Style item (renderer, importer, validators)
│   │   ├── errors.py           # StudioError hierarchy (one handler in app.py) + StudioDocumentSchemaError
│   │   ├── services/           # artist, cast (CastService: members, references that pin library assets, looks; lock order artist → cast member → reference/look → assets), track_audio (TrackAudioService: a track's audio versions that pin library audio; lock order track → audio version → assets; `build_audio_outs` is the one batched reader), memory (MemoryService: artist memories CRUD, lock order artist → memory), project, track, version (idempotent create, `origin` required), export, importer (SunoImportService), project_deletion_guard, run (StudioRunService, request side), run_executor (StudioRunExecutor, worker side, generic over run kinds — names none), run_kinds/ (the per-kind seam: `intake` = request side, no langgraph; `plan` / `lyrics` / `revise_lyrics` / `storyboard` / `shot_prompt` = worker-side handlers that load the graphs; `registry`), take_cast (the cast facts a take and the shot-prompt run read), run_context (MemoryArtistContextProvider: the project's artist + concept + selected memories; RunContextBuilder), run_events, suno_generation_events (post-commit publisher), timeline (TimelineService: realized timelines of an audio version + LRC / SRT export; lock order track → audio version → timeline), **memory_selection (`ArtistMemorySelector`: the ONE artist-keyed memory selection, shared by runs and chat), chat (ChatService, request side: chats, send), chat_context (`ArtistChatContextAssembler`), chat_events (`StudioChatEvents`, post-commit publisher), chat_mappers, memory_draft (MemoryDraftService), artwork (ArtworkService: pinned track/project images), held_media, holds, read_models**
│   │   ├── chat/               # Artist chat (S1-P2c, Key Convention 17): imports NO API module at run time; events leave through the `ChatEvents` port (`ports.py`)
│   │   │   ├── stream.py       # PURE `ReplyStream`: the sentinel buffer (first 32 chars held back) + delta coalescing (≥100 ms or ≥200 chars), injectable clock
│   │   │   ├── window.py       # PURE history window (≤ 20 messages, ≤ 16,000 chars, stops at the first that does not fit)
│   │   │   ├── discography.py  # PURE `<discography>` packing (≤ 6,000 chars, P2b-3 rule)
│   │   │   ├── draft.py        # `MemoryDraftDraft` (the model's reply) + `check_memory_draft` (memory normalisers + `MemoryContent` limits, RD6)
│   │   │   ├── prompts/        # `chat_v1.py` (`⟦declined⟧` sentinel), `memory_draft_v1.py` (a published prompt is changed by a new version)
│   │   │   ├── jobs.py failures.py ports.py refunds.py   # job dataclasses (no session), `ERR_*` codes, the events port, the one refund helper
│   │   │   ├── supervisor.py   # `ChatTaskSupervisor` (DI singleton): one asyncio task per reply / draft; finish or fail + refund by guarded update
│   │   │   └── sweep.py        # `ChatSweeper`: fails + refunds `pending` rows older than deadline + 30 s
│   │   ├── takes.py            # PURE (S4b): shot_fingerprint, pick_references, compose_shot_prompt, take_duration_s, take_usable, image_markers (no I/O, no src.api / src.db)
│   │   ├── importers/          # PURE importers: suno_alignment.py (Suno's aligned pieces → a timeline, SL-6); the Suno-text import: suno.py (parser), suno_build.py (ids/carry-over/provenance), subtraction.py (artist tags), roundtrip.py
│   │   └── renderers/          # base (projections), projection.py, suno.py (deterministic TargetRenderer registry; render_header is the one header writer), timed_lyrics.py (LRC / SRT over a TimedLyricsProjection)
│   │   ├── planner/            # PORTS ONLY (no httpx / sqlalchemy / src.api; imports `src.llm.port` and nothing else of src.llm): errors.py (PlannerStateError), outcome.py (PlanReady / LyricsReady / ONE RunRefused / ONE RunRejected for every kind, RunWarning — no langgraph), context.py (ArtistContextProvider, RunContextSnapshot v3), **memories.py (PURE: `render_memory(memory, key)` / `rendered_size` / `select_memories` / `memory_ids_for_keys` - the ONE place a memory becomes prompt text, with its `m<n>` key, and the one selection rule)**, drafts.py, mapping.py, validate.py, policy.py, **syllables.py (the counters: `counter_for`)**, lyric_checks.py (syllable range + avoid-words), lyrics_mapping.py (draft ↔ document; the ONE place the model's 1-based numbering is converted), lyrics_review.py, prompts/{blocks,lyric_blocks,memory_blocks,plan_v1,plan_v2,lyrics_v1,lyrics_v2,revise_lyrics_v1,revise_lyrics_v2}.py (`*_v2` are the prompts the runs use: byte-identical to v1 without memories), graphs/{ask,plan,lyrics,revise_lyrics}.py (the ONLY place langgraph is imported; `ask.py` is the shared re-ask loop)
│   │   ├── run_requests.py     # PlanRunRequest / LyricsRunRequest / ReviseLyricsRunRequest tagged union, RunInputs, normalize_run_request
│   │   └── run_failures.py     # errors + graph outcomes → a run's error_code (pure; `match` over the outcome union)
│   ├── db/
│   │   ├── models/
│   │   │   ├── storage.py      # GenerationJob (+ lineage FKs), UserImage, GenerationOutput
│   │   │   ├── user.py         # User, RefreshToken
│   │   │   ├── billing.py      # TokenAccount, TokenTransaction, PricingRule, Payment
│   │   │   ├── gpu_session.py  # GpuSession — Vast.ai node lifecycle tracking
│   │   │   ├── health.py       # HealthSnapshot — persisted health check results
│   │   │   ├── push_subscription.py  # PushSubscription — Web Push endpoint + keys
│   │   │   ├── legal.py        # LegalAcceptance — append-only accept/withdraw events
│   │   │   ├── external_account.py  # ExternalAccountLink — a connected third-party account (tokens as ciphertext only)
│   │   │   ├── mcp_oauth.py    # McpOAuthClient, McpOAuthGrant, McpOAuthToken
│   │   │   ├── feedback.py     # FeedbackReport — in-product problem reports (no FK on asset ref)
│   │   │   ├── studio.py       # + StudioShotTake, StudioShotPick (S4b)
│   │   │   ├── studio_cast.py  # StudioCastMember, StudioCastReference (hold_id NOT NULL UNIQUE), StudioCastLook, StudioCastLookReference
│   │   │   └── library.py      # LibraryAssetMetadata (favorite/title/project_id, polymorphic asset_type+asset_id),
│   │   │                       #   LibraryProject, LibraryTag, LibraryAssetTag (many-to-many join),
│   │   │                       #   LibraryAssetHold (typed NO ACTION FKs to user_images / generation_outputs),
│   │   │                       #   LibraryAudioProfile and LibraryAudioAnalysis (typed CASCADE FKs)
│   │   ├── repositories/
│   │   │   ├── user.py         # UserRepository
│   │   │   ├── billing.py      # BillingRepository
│   │   │   ├── job.py          # JobRepository — GenerationJob CRUD
│   │   │   ├── output.py       # OutputRepository — GenerationOutput CRUD
│   │   │   ├── user_image.py   # UserImageRepository — UserImage CRUD + storage stats
│   │   │   ├── health.py       # HealthSnapshotRepository — insert, list_range, cleanup
│   │   │   ├── push_subscription.py  # PushSubscriptionRepository — upsert/delete/list, keyset batch for broadcast
│   │   │   ├── library.py      # LibraryRepository — UNION list_assets over user_images+generation_outputs,
│   │   │   │                   #   lineage walks, metadata upsert/purge (both branches product_id-scoped by construction)
│   │   │   ├── library_hold.py     # LibraryHoldRepository — library_asset_holds (locking reads, insert, release + re-arm, counts); no flush/commit
│   │   │   ├── library_project.py  # LibraryProjectRepository
│   │   │   ├── library_tag.py      # LibraryTagRepository — CRUD + batched tag lookups + bulk add/remove
│   │   │   ├── studio_cast.py      # StudioCast{Member,Reference,Look}Repository — cast CRUD; a reference's asset is read by joining its hold
│   │   │   ├── studio_track_audio.py  # StudioTrackAudioRepository — audio versions CRUD; the asset is read by joining its hold, `is_current` by joining the track; timeline facts in the same SELECT
│   │   │   ├── studio_storyboard.py   # immutable shot lists, per-audio numbering and selection
│   │   │   ├── studio_takes.py        # StudioTakeRepository (takes joined to job + output, the submitter's guarded transitions and per-user-capped claim), StudioShotPickRepository
│   │   │   ├── studio_audio_analysis.py  # read analysis through an audio's library hold
│   │   │   ├── library_audio_analysis.py # upsert the per-asset analysis cache
│   │   │   ├── studio_timeline.py     # StudioAudioTimelineRepository — timeline versions, per-audio counter, current pointer, one-SELECT export read
│   │   │   ├── library_audio.py    # LibraryAudioProfileRepository — audio profile insert, the one-SELECT overview / windowed detail peaks reads, backfill queries
│   │   │   ├── legal.py        # LegalAcceptanceRepository — insert-only add_many + latest_per_type (no update/delete)
│   │   │   ├── external_account.py  # ExternalAccountLinkRepository — upsert / lock / update_tokens / delete_all_for_user
│   │   │   ├── mcp_oauth.py        # McpOAuthRepository — the OAuth server's client and grant stores; no commit
│   │   │   └── feedback.py     # FeedbackReportRepository — add, list_page (keyset + email join), get_for_update
│   │   └── session.py          # DatabaseManager, async session factory
│   └── main.py                 # Granian entrypoint
├── config/
│   └── bundles/                # ComfyUI workflow bundles (YYMMDD-nn versioned)
├── legal/                      # Legal documents: manifest.toml + {product}/{doc_type}/{YYYY-MM-DD}.md
│                               #   (copied into the Docker images; tests use tests/fixtures/legal/)
├── alembic/
│   ├── env.py                  # Async migration env
│   ├── script.py.mako          # Migration template
│   └── versions/               # Migration files (sequential: 001, 002, 003, ...)
├── tests/
├── docker-compose.yml          # Base compose config
├── docker-compose.dev.yml      # Dev overrides (hot reload, exposed ports)
├── docker-compose.prod.yml     # Production overrides
├── Dockerfile                  # Multi-stage production build
├── Dockerfile.dev              # Dev build with hot reload
├── Makefile                    # Common commands
├── alembic.ini
├── pyproject.toml              # Apex dependencies
└── .env.example                # Environment template
```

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
- **Repository** (`src/db/repositories/`): `UserRepository`, `BillingRepository`, `JobRepository`, `OutputRepository`, `UserImageRepository` — all DB queries go here. Receive `AsyncSession`. Never imported directly by routes.
- **Models** (`src/db/models/`): SQLAlchemy 2.1 declarative models using `Mapped[]` and `mapped_column()`.
- **In-flight jobs cannot be soft-deleted** (`JobRepository.soft_delete` is one conditional `UPDATE … WHERE status NOT IN (JobStatus.in_flight())` returning `SoftDeleteOutcome`; the route answers 409 `job_in_progress`). Enforced by `ck_generation_jobs_not_deleted_in_flight` (migration 054), so a lifecycle query's `is_deleted` filter can never hide a charged job. Retention only soft-deletes finished jobs.

### Dependency Injection

Litestar DI is configured in `src/api/dependencies/common.py`:

```python
# Singleton services initialized at startup in init_services()
dependencies = {
    # Authentication services
    "auth_service": Provide(get_auth_service, sync_to_thread=False),
    "user_service": Provide(get_user_service, sync_to_thread=False),
    # Core services
    "workflow_service": Provide(get_workflow_service, sync_to_thread=False),
    "settings": Provide(provide_settings, sync_to_thread=False),
    # Storage services
    "r2_storage": Provide(get_r2_storage, sync_to_thread=False),
    "session": Provide(get_db_session),  # request-scoped
    "user_content": Provide(get_user_content, sync_to_thread=False),  # request-scoped
    # Grok services
    "grok_job_service": Provide(get_grok_job_service, sync_to_thread=False),
    "wan_job_service": Provide(
        get_wan_job_service, sync_to_thread=False
    ),  # Alibaba Model Studio (Wan)
    # Billing services
    "billing_service": Provide(get_billing_service, sync_to_thread=False),
    "pricing_service": Provide(get_pricing_service, sync_to_thread=False),
    "organization_service": Provide(get_organization_service, sync_to_thread=False),
    "payment_service": Provide(get_payment_service, sync_to_thread=False),
    # Email services
    "email_verification_service": Provide(get_email_verification_service, sync_to_thread=False),
    # Unified job / generation services
    "unified_job_service": Provide(get_unified_job_service, sync_to_thread=False),
    "generation_service": Provide(get_generation_service, sync_to_thread=False),
    # Real-time events
    "event_bus": Provide(get_event_bus, sync_to_thread=False),
    "sse_ticket_service": Provide(get_sse_ticket_service, sync_to_thread=False),
    # Product context (set by ProductMiddleware, extracted here as DI)
    "product_config": Provide(get_product_config, sync_to_thread=False),  # ProductConfig
    "product_id": Provide(get_product_id, sync_to_thread=False),  # str slug
    # JWT service (needed by auth routes to mint content tokens)
    "jwt_service": Provide(get_jwt_service, sync_to_thread=False),
    # Content proxy + library (request-scoped)
    "content_proxy": Provide(get_content_proxy, sync_to_thread=False),
    "library_service": Provide(get_library_service, sync_to_thread=False),
    "library_project_service": Provide(get_library_project_service, sync_to_thread=False),
    "library_tag_service": Provide(get_library_tag_service, sync_to_thread=False),
    # Media Project Studio (request-scoped; 404 unless STUDIO_ENABLED + product feature)
    "studio_artist_service": Provide(get_studio_artist_service, sync_to_thread=False),
    "studio_project_service": Provide(get_studio_project_service, sync_to_thread=False),
    "studio_track_service": Provide(get_studio_track_service, sync_to_thread=False),
    "studio_version_service": Provide(get_studio_version_service, sync_to_thread=False),
    "studio_export_service": Provide(get_studio_export_service, sync_to_thread=False),
    "studio_timeline_service": Provide(get_studio_timeline_service, sync_to_thread=False),
    "studio_suno_import_service": Provide(get_suno_import_service, sync_to_thread=False),
    # planner runs: only reachable behind STUDIO_RUNS_ENABLED (the registry exists then)
    "studio_run_service": Provide(get_studio_run_service, sync_to_thread=False),
    # artist chat: only reachable behind STUDIO_CHAT_ENABLED (the ChatTaskSupervisor singleton exists then)
    "studio_chat_service": Provide(get_studio_chat_service, sync_to_thread=False),
    "studio_memory_draft_service": Provide(get_studio_memory_draft_service, sync_to_thread=False),
    # Suno link: only reachable behind SUNO_LINK_ENABLED (the Suno stack of dependencies/suno.py
    # exists then); the closure also serves DELETE /v1/users/me with the link switched off
    "external_account_service": Provide(get_external_account_service, sync_to_thread=False),
    "external_account_closure": Provide(get_external_account_closure, sync_to_thread=False),
    "suno_link_service": Provide(get_suno_link_service, sync_to_thread=False),
    "suno_library_service": Provide(get_suno_library_service, sync_to_thread=False),
    "suno_song_import_service": Provide(get_suno_song_import_service, sync_to_thread=False),
    # Suno generation: only reachable behind SUNO_GENERATION_ENABLED (request side; the worker
    # builds its own processor)
    "suno_account_service": Provide(suno_wiring.get_suno_account_service, sync_to_thread=False),
    "suno_generation_service": Provide(get_suno_generation_service, sync_to_thread=False),
    "suno_generation_queries": Provide(get_suno_generation_queries, sync_to_thread=False),
    "suno_song_keep_service": Provide(get_suno_song_keep_service, sync_to_thread=False),
    "suno_song_stream_service": Provide(get_suno_song_stream_service, sync_to_thread=False),
    # Idempotency
    "idempotency_service": Provide(get_idempotency_service, sync_to_thread=False),
    # Health
    "health_service": Provide(get_health_service, sync_to_thread=False),
    # GPU sessions
    "gpu_session_service": Provide(get_gpu_session_service, sync_to_thread=False),
    # Internal provisioning callbacks (node bearer auth validated in handler)
    "provisioning_callback_service": Provide(
        get_provisioning_callback_service, sync_to_thread=False
    ),
    # Web Push (503 via get_push_service when VAPID keys/Redis not configured)
    "push_service": Provide(get_push_service, sync_to_thread=False),
    # Legal documents: registry singleton, request-scoped acceptance service,
    # and the client IP/UA evidence context (get_real_ip + User-Agent)
    "legal_registry": Provide(get_legal_registry, sync_to_thread=False),
    "legal_acceptance_service": Provide(get_legal_acceptance_service, sync_to_thread=False),
    "request_context": Provide(provide_request_context, sync_to_thread=False),
    # In-product problem reports (request-scoped, commit-free)
    "feedback_service": Provide(get_feedback_service, sync_to_thread=False),
    # MCP and its OAuth server: only reachable behind MCP_ENABLED (the routes answer 404 without it)
    "mcp_authorization_server": Provide(
        mcp_wiring.get_mcp_authorization_server, sync_to_thread=False
    ),
    "mcp_consent_service": Provide(mcp_wiring.get_mcp_consent_service, sync_to_thread=False),
    "mcp_principal": Provide(mcp_wiring.get_mcp_principal, sync_to_thread=False),
    "studio_catalog_service": Provide(mcp_wiring.get_studio_catalog_service, sync_to_thread=False),
}
```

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

4. **SQLAlchemy 2.1 style** — `Mapped[]` type annotations, `mapped_column()`, async sessions via `asyncpg`.
   - Multi-column statements are typed with the variadic form: `Select[FeedbackReport, str]`, not `Select[tuple[FeedbackReport, str]]`.
   - Result rows are unpacked directly (`for a, b in result.all()`, `dict(result.all())`) — never `.tuples()`, which is deprecated in 2.1. Repositories still annotate returns as `tuple[...]` / `Sequence[tuple[...]]`; don't retype them to `Row[...]`.
   - PostgreSQL `DISTINCT ON` uses `.ext(distinct_on(col))` from `sqlalchemy.dialects.postgresql`; `Select.distinct(col)` with an expression is deprecated. (`func.distinct(...)` inside an aggregate is the plain SQL `DISTINCT` and is unaffected.)
   - `SADeprecationWarning` is an error under pytest (`filterwarnings` in `pyproject.toml`), so a deprecated call on any exercised path fails the suite.

5. **Repository pattern** — `BaseRepository` provides shared `get`-with-optional-owner and cursor pagination helpers. Domain repositories (`JobRepository`, `OutputRepository`, `UserImageRepository`, `UserRepository`, `BillingRepository`, `LibraryRepository`, `LibraryProjectRepository`, `LibraryTagRepository`) wrap all DB queries. Injected with `AsyncSession`. All query methods must accept and filter by `product_id` where applicable.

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

9. **Billing events are post-commit only** — `BillingService` (`src/api/services/billing.py`) is a stateless, side-effect-free event-builder: every ledger-mutating method (`check_and_reserve`, `credit`, `refund`, `partial_refund`, `admin_adjust`, `settle_session_usage`) returns a `BalanceEvent` (via `BillingResult`/`SettleUsageResult`) instead of publishing it. Callers **must** publish it via `EventBus.publish_balance(event)` strictly *after* `session.commit()` succeeds — publishing before commit would let a rolled-back transaction produce a phantom balance update to SSE subscribers. `EventBus.publish_balance` no-ops safely on `None` and never raises.
   - NowPayments IPN underpayments/overpayments auto-credit proportionally via a ledger-delta (never held for manual review) — `PaymentStatus.PARTIALLY_PAID` is informative and non-terminal; only `COMPLETED` blocks IPN reprocessing.
   - Balance-event targets are resolved from the account row (owner / org members), not from the caller. `credit()` takes no `user_id` param — like `admin_adjust`, it resolves SSE targets via the shared `BillingService._resolve_event_targets()` helper (personal account → `account.user_id`; enterprise account → all org members).

10. **Product-awareness in new code** — when adding new routes/services:
   - Inject `product_config: ProductConfig` and/or `product_id: str` via Litestar DI
   - Pass `product_id` to all repository and service calls
   - Every new DB model must have `product_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)`
   - Every new DB table in migrations must include `sa.Column("product_id", sa.String(32), nullable=False)`

11. **Tiered free-amount top-up** — `POST /v1/billing/topup/{stripe,nowpayments}` take `amount_usd: int` (whole USD, not a `package_id`). Discount tiers (`Settings.billing_pricing_tiers`, e.g. `{10: 0, 50: 0, 100: 5, 250: 10}`) apply the highest threshold at or below the amount to the **price paid**, never the token count — `tokens_granted = amount_usd * Settings.billing_tokens_per_usd` is always the full pre-discount value; `Payment.amount_usd` stores `total_due` (the discounted charge). `src/core/topup_pricing.py` (`build_quote`, `resolve_discount`, `topup_tiers_for`) is the single pure-math source of truth — both `PaymentService` (the actual charge) and `GET /v1/billing/topup/options` (the UI summary) call it, so they can never disagree. NowPayments IPN crediting is proportional and **uncapped** on overpayment (`target = floor(tokens_granted * ratio)`, ratio in `[0.99, 1.01]` snaps to full) — deliberately overpaying a low-tier invoice buys tokens at that tier's worse discount than the correct higher-tier invoice would, so uncapped crediting is arbitrage-free. There is no DB-backed tier table or admin CRUD yet (env-config + restart); `topup_tiers_for(product_id, settings)` is the seam for per-product pricing later.

12. **Cursor-only pagination** — all paginated endpoints use keyset (cursor) pagination via `CursorPage[T]` with the `limit+1` fetch pattern. **Never use `OFFSET`-based pagination.** Cursor pagination is stable under concurrent inserts, avoids O(offset) scans, and is the project standard established in `docs/designs/pagination-unification-design.md`.
    - Repository `list_*` methods accept `cursor_ts: datetime | None` and `cursor_id: UUID | None` — not `offset`.
    - `BaseRepository._list_by_user_cursor()` provides the shared implementation.
    - Cursor encoding/decoding lives in `src/api/schemas/pagination.py` (`encode_cursor` / `decode_cursor`).
    - The `has_more` flag is derived from `len(results) > limit` — no `COUNT(*)` queries for pagination.

13. **Library asset identity & capabilities** — `src/core/library_ref.py`'s `AssetRef`/`parse_asset_ref`/`format_asset_ref` are the only way a client-supplied `asset_ref` (`"upload:<uuid>"` / `"output:<uuid>"`) is resolved: parse → typed lookup → ownership + product check, never a bare-UUID try-both-tables lookup. `LibraryRepository.list_assets` is a `UNION ALL` over `user_images` + `generation_outputs` (the `media_type` filter is a **positive prefix match** — `image/%`, `video/%`, `audio/%` — never `NOT LIKE 'video/%'`, which would list audio as images), keyed by a 3-part cursor (`encode_library_cursor`/`decode_library_cursor`, alongside the regular cursor helpers in `src/api/schemas/pagination.py`) so pagination has one strict total order across both tables — a cursor is rejected if replayed under a different `sort`. `available_actions` on every library item is resolved by `resolve_library_actions()` (`src/api/services/library_capabilities.py`) — a pure, table-driven function of media type + whether the asset has generation metadata; never infer actions from `source` in route/service code. `library_asset_metadata`/`library_asset_tags` are polymorphic (`asset_type` + `asset_id`, no FK) — any path that deletes an asset (single delete, bulk delete, or the retention sweeper) must also purge its metadata/tag rows explicitly, or they leak as orphans.
    - **Asset holds (S1-P3, migration 061)** — the library owns a pin mechanism any bounded context may use: `library_asset_holds` (`LibraryAssetHold`, `AssetHoldService` in `src/api/services/library_holds.py`). A holder is an opaque namespaced `(holder_kind, holder_id)` (`"studio.cast_reference"`, `"studio.track_audio"`, `"studio.track_artwork"`, `"studio.project_artwork"`); **the library never imports the context behind it** (D12). **Holders declare the media kinds they accept (S2a):** `hold(ref, *, holder, user_id, product_id, accept: frozenset[MediaKind])` — `accept` is required with no default; the cast passes `{IMAGE}`, a track's audio version `{AUDIO}`; an asset of another kind (or one whose content type is no library kind) is `AssetNotEligibleError(MEDIA_KIND_NOT_ACCEPTED)` → `422 asset_not_eligible`, `detail.reason = "media_kind_not_accepted"` (it replaced `not_an_image`). A new holder decides its kinds; a new `MediaKind` is held by nobody until a holder says so. A held asset is never swept, cannot be deleted by **any** path, and when its **last** hold is released its retention clock restarts (`expires_at = greatest(expires_at, now() + RETENTION_DAYS)`, once, serialized by `FOR NO KEY UPDATE` on the released assets in ascending id order, uploads then outputs). **The database is the guard:** the two asset columns are typed FKs with **`ON DELETE NO ACTION`** (never `RESTRICT`: a user hard-delete removes holds and assets in one statement), so a delete that forgot to check fails with `fk_library_asset_holds_*` (`HOLD_ASSET_FKS`) and every path maps that to a typed `409 asset_held` after a rollback, never a 500. The service never commits or flushes (the studio calls it inside its own transaction) and reads no settings (`retention_days` is wired by DI).
      - **Every delete path refuses a held asset:** `LibraryService.delete_asset` returns `AssetDeleteOutcome` (`DELETED`/`NOT_FOUND`/`HELD`) and checks holds **before** the metadata/tag purge (a refused delete changes nothing); bulk delete reports `error: "asset_held"` per item and continues; `JobRepository.soft_delete` locks the job `FOR UPDATE`, looks for holds **in a new statement**, then runs its conditional `UPDATE` (`SoftDeleteOutcome.HELD`; an `UPDATE … WHERE NOT EXISTS` alone would miss a hold that committed during the lock wait); the retention sweep's `get_expired` adds `NOT EXISTS (hold)` + `FOR UPDATE SKIP LOCKED` and, if the FK still refuses a batch, logs `content_retention.hold_conflict`, rolls the batch back and retries next tick. `OutputRepository.delete_batch` was removed (no callers). A new delete path must join this list.
      - **`hold()` lock order:** upload `FOR KEY SHARE`; output `FOR KEY SHARE`, **then** its job `FOR SHARE` (state re-read under that lock). Output **before** job, because the sweep locks an output `FOR UPDATE` and then `UPDATE`s its job: job-first deadlocks with it on a single-output job (a test holds this). Eligibility: a kind in the holder's `accept`, not a derivative, an output's job `COMPLETED` and not deleted; foreign / cross-product / missing are one `AssetNotFoundError`.
      - `held: bool` is a required field of `LibraryAssetItem` / `LibraryAssetDetail` / `LibraryOutputItem` (an `EXISTS` in both `UNION ALL` branches, no per-item query); `expires_at` keeps its meaning. `build_media_object` (`library_media.py`) is the one place a `MediaObject` is built.
      - **`expiring` / `expiring_soon` use the effective expiry: a held asset never expires (`PINNED_EXPIRY`, `src/core/library_limits.py`)** — both `UNION ALL` branches select it as `expiry_key` (built once from the `held` `EXISTS`), and the sort's cursor is built from `expiry_key`, never `expires_at`.

14. **Legal documents & acceptance** — versioned markdown in `legal/{product}/{doc_type}/{YYYY-MM-DD}.md`, declared in `legal/manifest.toml` (strict bijection, strictly increasing versions, first version must set `requires_reacceptance`, and every entry pins the normalized-content SHA-256). **Published versions are immutable:** change text by publishing a new dated file, never editing an accepted version in place. Version = effective date (UTC); "current" = latest `version <= today`; "required" = latest effective version with `requires_reacceptance`. `LegalDocumentRegistry` is built once in `init_services()` (a hash mismatch, an unsatisfiable `ProductConfig.required_legal_documents`, or — in production — a `DRAFTING NOTE`/unresolved bracket placeholder fails startup) and exposed on `app.state["legal_registry"]`. Acceptances are append-only rows in `legal_acceptances` (version + `content_sha256` + IP + UA + source); sensitive-data consent withdrawal is recorded only by `DELETE /v1/users/me`.
    - **Enforcement lives in `auth_guard`**: access tokens carry an `lgl` claim (`required_digest` the user had satisfied at mint time, computed in `AuthService._create_token_pair` for register/login/refresh). On every non-safe method (anything but GET/HEAD/OPTIONS) the guard compares it to the registry's current digest — no DB hit — and raises `428 legal_acceptance_required` on mismatch. **New mutating routes are enforced by default.** Opt out only with `opt={"legal_exempt": True}` (`LEGAL_EXEMPT_OPT`), and add the route to the pinned set in `tests/unit/security/test_legal_guard.py`. `content_auth_guard` is not enforced.
    - **Ledger write rule:** every `legal_acceptances` write first takes the per-user advisory lock (`LegalAcceptanceRepository.lock_user_ledger`). Event order is `seq` (`BIGINT GENERATED ALWAYS AS IDENTITY`, drawn at INSERT under that lock), **never timestamps** — `created_at` is `clock_timestamp()` insertion-time evidence only. `record_acceptances` re-reads `users.is_active` (plain column `SELECT`, no row lock) *after* the lock and raises `LegalAccountInactiveError` (401 `account_inactive`), so an acceptance can't land after a concurrent closure's `WITHDRAW`.
    - After `POST /v1/legal/acceptances` the client must `POST /v1/auth/refresh` to get a token with the new `lgl` (the legal controller never mints tokens). For signup and re-acceptance, fetch `/v1/legal/current` first and then each document with its exact `?version=` — never render the cacheable current alias and submit a separately fetched hash. Frontend contract: `docs/contracts/legal-documents-contract.md`.

15. **OAuth sign-in** — server-side OIDC code flow (Google today) in `src/api/services/oauth/`, routes in `src/api/routes/oauth.py`, identities in `user_identities` (`UserIdentity`, `password_hash` is nullable for OAuth-only users). Per-product clients via `ProductConfig.oauth_clients` → `Settings.google_oauth_client_*_{slug}` + `api_public_url_{slug}` (the only redirect_uri source); `OAuthProviderRegistry.is_enabled` gates `/authorize` and `product-info`. State/handoff/ticket are single-use Redis values (`oauth:flow|handoff|signup:*`, `GETDEL`) bound to the `apex_oauth_tx` cookie; tokens are minted only at `/exchange` and `/complete-signup`; the callback commits DB writes **before** writing the handoff. Unknown identities create **no rows** until `complete-signup` (legal acceptance first). A same-email local account is linked (verified: password and sessions kept) or, if its email was never verified, **claimed** (D5'): `UserRepository.claim_unverified_email` (conditional UPDATE — sets `email_verified_at`, clears `password_hash`) then `SessionTerminationService.terminate_all`, all before the callback commit; `identity_conflict` is checked *before* any claim, and `AuthService.issue_session` waits out the revocation epoch's second so the exchange token isn't born revoked. There is no `account_exists_unverified` error. Self-closure deletes identities; admin deactivation keeps them. Contract: `docs/contracts/oauth-contract.md`.

16. **Registry-driven video validation & pricing** — `ModelMeta.video` (`VideoMeta`, `src/core/model_registry.py`) is the single source for video limits: `min_duration`/`max_duration`, `resolutions`, `supported_parameters` (`VideoParameter`: `audio`, `prompt_extend`), `input_anchored_modes`, `input_video` (`InputVideoConstraints`: accepted `formats`, `min_duration_ms`/`max_duration_ms`, `max_bytes`; `None` = the model takes no video source — non-`None` exactly when a mode accepts `MediaKind.VIDEO`), `max_combined_duration`, `bills_input_video_seconds`. Every field is required with **no default** — a new video model must decide each one. `GenerationService.generate()` validates against it **before any billing call** (`src/api/services/generation/video_validation.py`: request phase, then resolved-source phase for V2V); never re-implement these rules in a provider's `validate()`. An optional parameter sent non-`None` to a model that doesn't declare it raises `UnsupportedGenerationParameterError` (also for image models). `ModelMeta.seed_range` (`SeedRange`; `None` = unbounded, Wan is 0–2147483647) is enforced for **every** model by `validate_seed` (`generation/request_validation.py`) before any billing call; `null`/omitted always means random and `-1` is rejected, so there is one spelling of "random". Pricing: `quote = (token_cost + input_token_cost·k + per_second_token_cost·billed_seconds) · n`, with `billed_seconds = duration (+ input-video seconds when bills_input_video_seconds)`; `pricing_catalog.video_resolution` (NULL = any) selects the rule by four tiers (model+resolution → model → resolution → wildcard) and image jobs never match a resolution-specific rule. A per-second rule priced with `billed_seconds == 0` raises. Per-provider charge/refund rules come from `ProviderBillingPolicyRegistry.from_settings(settings)`.

17. **Media Project Studio** (`src/studio`, `src/db/{models,repositories}/studio.py`, `src/api/routes/studio_*.py`; contract `docs/contracts/studio-contract.md`). Behind `STUDIO_ENABLED` (default off) **and** the `studio` product feature: `studio_feature_guard` answers **404** (not 403) and runs *before* `auth_guard` on every studio controller (`guards = [studio_feature_guard, auth_guard]`). The container is the existing `LibraryProject` + a 1:1 `studio_project_profiles` row; tracks are ordered inside it; **Plan** and **Lyrics** are versioned separately. Invariants:
    - **Versions are immutable full snapshots** in a per-(track, kind) tree; `schema_version` + an Alembic data migration on breaking change (`decode_stored` raises `StudioDocumentSchemaError` — a 500 — on an unknown version, never a fallback). Version numbers come from per-track counters taken under the **track row lock** (`allocate_version_number`), never `max()+1`, and are never reused.
    - **Create is naturally idempotent**: `UNIQUE NULLS NOT DISTINCT (track, kind, parent, content_hash)`; an identical sibling → `200` replay (no new row, no number) that **still applies `make_current`**; content equal to its parent → `409 version_unchanged`. The hash is over the *normalized* document (NFC + trim + collapse whitespace; case-insensitive comparisons use `str.casefold()`). No `Idempotency-Key`. **Every stored version decodes (RD7)**: `DocumentVersionService.create` runs `decode_stored` on the exact JSONB it is about to insert and raises `RuntimeError` (nothing written, no number allocated) if it would not.
    - **The current (plan, lyrics) pair is always compatible** (`check_pair_compatible`). The decision is made *before* any write, so a `409` writes nothing. Incompatible lyrics on a plan create: `incompatible_lyrics="reject"` (default, 409) or the caller's explicit `"detach"` (clears the lyrics pointer, keeps the version, response `lyrics_detached: true`) — `"detach"` requires `make_current=true` (else `422`, issue `requires_make_current`, raised before any read). No silent auto-detach. A non-null current pointer whose row cannot be read is a broken invariant: it raises `RuntimeError` (→ catch-all 500, via `require_current_row`), never `None` — no path may treat it as "no document" or skip the compatibility check.
    - **Same-track integrity lives in the database**: composite FKs `(parent, track, kind)`, `(based_on_plan, track)`, `(current_*, track)`; lyrics ⇔ `based_on_plan_version_id` CHECK; lyrics pointer needs a plan pointer CHECK. `tracks → profile` and `profile → artist` are **NO ACTION** (not RESTRICT) so the user hard-delete cascade is order-independent.
    - **Locks**: library project → profile → track. Library-project deletion locks the library row `FOR UPDATE` before guards and hooks, serializing it with inserts of dependent profiles. Profile row before `next_position`/reorder/disable/track delete; track row before numbering/pointers/version delete; always profile → track; **artist PATCH is a locked read-modify-write (RD8)** — `StudioArtistRepository.lock` (`FOR UPDATE`) before the stored lists are read and merged, so overlapping PATCHes never lose each other's fields or persist a `tag_conflict` (it locks only the artist row, so it joins no lock order). Repositories use Core `insert/update … RETURNING`, never `flush()`/`commit()`; locking reads use `populate_existing`. **A request that needs a track *and* the rows its current pointers name without taking the lock reads them in ONE statement** (`StudioTrackRepository.get_with_current_versions`, an outer join): separate statements are separate `READ COMMITTED` snapshots, so a concurrent "switch current + delete the old version" would leave the first read's pointer naming a row that is gone (a spurious 500 / 404, or a refunded run). Used by `RunContextBuilder`, `TrackService.get_detail`, the export of the current pair and the import dry run; the real import and every version write read the pointers under the track lock instead. Do not take the track lock inside a run claim (it holds run locks: the order is track, then run).
    - **Validation collects all issues** into one `422 document_invalid` (`detail.issues=[{path, code}]`, paths never contain text). Size caps are validation issues too, checked after normalization: lyrics text ≤ `MAX_LYRICS_TEXT_CHARS` (20,000 code points in total → `lyrics_too_long`) and every normalized document ≤ `MAX_DOCUMENT_BYTES` (131,072 B of compact `msgspec.json.encode` → `document_too_large`); the wire schema alone would allow megabytes per version. **Every length limit is re-checked after normalization (RD6)**: NFC can expand a value past what msgspec checked on the raw request (U+0958 → 2 code points, U+FB2C → 3), so `collect_text_issues` (`src/studio/constraints.py`) walks `msgspec.inspect.type_info` of the normalized Struct and reports `too_long_after_normalization` at the wire path — the limits declared on the wire Structs are the only source, no per-call-site copies; artist/track/profile requests are checked the same way on a `msgspec.structs.replace` copy. **The same walker refuses U+0000 in every string**, with or without a declared limit (`invalid_character`): the API already refuses a request that carries one (see "U+0000 and SQL parameters"), so this is the check for text the **server** builds. A planner reply with a NUL is re-asked within the call budget, then fails `plan_invalid` / `lyrics_invalid` and is refunded; a memory draft fails `memory_draft_invalid`; an aligner's timeline is caught by `check_timeline_limits`. A new studio write path must pass its text through the walker; no Struct needs its own NUL pattern. Artist names are unique by `lower(name)` (PostgreSQL has no `casefold`), so P1-15's casefold rule does not hold for names (`Straße` ≠ `STRASSE`) — an accepted deviation; tags and labels use `casefold`. All client-facing errors are `StudioError` subclasses rendered by **one** handler (`studio_error_handler`); messages are static. Logs carry ids/kinds/counts/codes only — never names, tags, lyrics, ideas or concepts.
    - **Renderers see projections, not documents** (`RenderablePlan`, `ArtistRenderInput`): `references`, `idea`, `notes`, persona and `aesthetic_references` have no field to leak through. Export is a pure `GET` that **always renders**: `length`/`limit`/`within_limit` per field (Suno limits are unofficial measurements), structured `warnings`, never truncation, never `(`/`)` it did not receive. The export defaults form a **pair**: no ids → the current plan + current lyrics; a plan id only → that plan alone (skeleton, never the current lyrics); a lyrics id only → the current plan + those lyrics; both → that pair; whatever lyrics are rendered are compatibility-checked, and the response's `lyrics_version_id` is exactly what was rendered. An `instrumental` section whose kind is not `instrumental` is cued (`[Drop: instrumental, …]`, first descriptor, case-insensitive dedupe) — never rendered as a bare header.
    - **Library ↔ studio coupling is one-way**: the library defines `ProjectDeletionGuard` and `ProjectDeletionHook` (`library_project_guards.py`); `LibraryProjectService(deletion_guards=…, deletion_hooks=…)` requires both (no defaults). DI passes `StudioProjectDeletionGuard` and `StudioProjectArtworkRelease`; the hook clears the profile pointer and releases artwork before the library project delete, in the same transaction; a project with tracks → `409 project_in_use` (`detail.blockers=[{code:"studio_tracks", count}]`), and an FK race at delete time is re-evaluated into the same 409. The library package must never import `src.studio`.
    - Studio mutations are legal-enforced like any other (never add them to the exempt set). Studio uses `PUT`, which is in the CORS allowed methods.
    - **Plan schema v3 (migration 067; schema v2 was migration 056).** `PlanDocument.instrumental` is a track-level flag, versioned with the plan, independent of the sections and the lyrics, **never inferred**; `sections` may be empty (renders `lyrics = ""`). Pair rule: an `instrumental` plan with any lyric line → `instrumental_plan_has_lines` (422 on lyrics create, 409 on make-current/set-current/export). New writes also refuse `reserved_descriptor` (the word `instrumental` in a section's `delivery`/`style.tags` — use the flag), `reserved_delivery_tag` (a line's delivery that reads as a section header) and `reserved_tempo_tag` (a plan `global_style.tags` item or an artist `style_tags` item that `src/studio/tempo.py::tempo_of` reads as a tempo, e.g. `80 BPM` — the tempo lives in `tempo_bpm` only, which is what makes the importer's first-tempo rule an exact inverse of the renderer's single trailing `<n> BPM`; no other list is checked, `300 BPM` is an ordinary tag); stored rows still decode. Migration 056 is **self-contained** (frozen `msgspec` copies of the document shapes, never imports `src`) and rehashes every v1 plan (`sha256("plan\n\n" + canonical json)` = the app's `content_hash`); its downgrade raises while any v2 plan is `instrumental` or has no sections. The export carries `instrumental`.
    - **Suno import** (`POST /v1/studio/tracks/{id}/imports/suno`, contract §10): the pure inverse of the renderer. `section_names.py` is the single vocabulary (renderer, validators and parser must never grow their own copies), `renderers.suno.render_header` the single header writer. `parse_suno` → `build_documents` (ids: reuse an unused current-plan section found in two passes — first the one whose whole rendered header line (`render_header`) equals the pasted line, so a label containing `:` and a reordered unchanged header keep their section — then the one whose rendered label equals the header name; else `uuid5(track_id, "suno-import:<ordinal>:<name>")`; `title` / `instrumental` the request leaves out come from the current plan, then the track / `false`, never reset to defaults; a current plan still holding a tempo-like global tag, or a project artist still holding a tempo-like style tag, is refused `reserved_tempo_tag` (plan paths `plan.global_style.tags[i]`, artist paths `artist.style_tags[i]`, all in one `ImportInvalid`); carry-over of what a header cannot say, I3a; artist tags subtracted by the smallest-`k` inverse of `dedupe_ci([*plan, *artist])`, preferring the current plan's own tags when they already render to the text) → `normalize_plan/lyrics` (issues re-addressed to pasted lines as `ImportInvalid`, 422 `import_invalid`, paths prefixed `plan.`/`lyrics.`) → persisted through `DocumentVersionService.create(..., origin=IMPORT)` under the track lock, **catching only `VersionUnchanged`** (never a broad `StudioError`, or a half-applied import could commit). A dry run takes no lock and writes nothing. `create`'s `origin` is a required keyword: the public route passes `USER`, the importer `IMPORT`. Documents built in code skip msgspec's decoding, so the importer re-checks array sizes with `collect_count_issues` (`too_many_items`).

    - **Planner runs (S1-P2a + S1-P2a-B, migrations 057 / 058; contract §11)** — five kinds, `plan`, `lyrics`, `revise_lyrics`, `storyboard` and `shot_prompt`; the storyboard rules are below, the shot-prompt ones under Shots and takes. `POST /v1/studio/tracks/{id}/runs` queues an LLM job; `StudioRunWorker` claims it (`FOR UPDATE SKIP LOCKED`), runs a LangGraph `plan` graph (draft → validate → revise ≤ 2 → done, ≤ 3 model calls, 180 s deadline) and saves the result as an **ordinary plan version** (`origin = llm`, `make_current = False`, parent = the plan current at claim — a run never changes a pointer; **if that plan was deleted while the run worked, the result becomes a child of the track's current plan at save, or a root, and the run records the warning `parent_version_replaced`** — a paid, valid result is never thrown away over its lineage anchor). Invariants:
      - **Own kill switch:** `STUDIO_RUNS_ENABLED` (default off) on top of `STUDIO_ENABLED`; the four run routes answer 404 (guards `[studio_feature_guard, studio_runs_guard, auth_guard]`), and the shared LLM registry, HTTP client (`Settings.llm_required`, today = `studio_runs_active`) and the worker exist only when runs are active. Startup fails (naming the setting, never a key) on an empty or bad `LLM_MODELS` / unknown `LLM_DEFAULT_MODEL` / unknown `STUDIO_LLM_MODEL_BY_KIND` value / missing API-key env var / non-https `base_url`. The studio's own routing is `model_key_for(kind, by_kind=…, default_key=…)` (`services/run.py`); the run service never sees the registry.
      - **Terminal once.** Every transition is a guarded `UPDATE … WHERE status = <expected> RETURNING` that bumps `revision` (`StudioRunRepository`); zero rows means the run moved on. **Lock order: track, then run** (the sweep takes only run locks). One active run per track is the partial unique index `uq_studio_runs_one_active_per_track` (a `shot_prompt` run is left out of it and has `uq_studio_runs_one_active_shot_prompt` instead) — matched on the `IntegrityError` inside a savepoint, never a prior `SELECT`. **The hourly run limit counts `studio_usage`, not `studio_runs`** (P2c remediation R2, see the usage-ledger bullet under the artist chat): deleting a track cascades its finished runs and must not reset it.
      - **Money:** the run row and its reservation (`check_and_reserve`, `job_id = run.id`) are written in one savepoint (a `402` leaves nothing); `failed` / `cancelled` refund in full in the same transaction as the guarded update; price 0 writes no ledger rows. Idempotency is a required `Idempotency-Key` stored on the run (`request_hash` covers track + normalized body).
      - **No session across an LLM call.** Claim, each stage update and the finish are separate short transactions; the success finish saves the version **and** marks the run `succeeded` atomically — zero updated rows (swept) rolls the whole transaction back. A crashed or timed-out run is failed `run_timeout` and refunded by the leader's sweep, **never re-executed**. A track with an active run cannot be deleted (`409 run_in_progress`).
      - **LLM port rule:** the planner (`src/studio/planner/**`) imports ports only; the one adapter (`src/llm/openai_compatible.py`) knows no vendor — providers, model ids and key *names* are `LLM_MODELS` configuration (users never pick the model). The draft Structs have no defaults (strict JSON schema); the model's plan is validated by `validate_built_document` (the importer's sequence + integer bounds) before anything is saved. Port errors carry no response text.
      - **Tracing off:** `force_tracing_off()` pins `LANGSMITH_TRACING` / `LANGCHAIN_TRACING_V2` to `false`, refuses truthy ones and `LANGSMITH_API_KEY` / `LANGCHAIN_API_KEY` when runs are enabled, and runs before the first `langgraph` import (`src/studio/planner/graphs/__init__.py`). Prompts reach the LLM provider and nowhere else.
      - **Outcome is a union, not a flag.** A finished graph is a `PlanRun` / `LyricsRun` whose `outcome` is `PlanReady(plan)` | `LyricsReady(lyrics, warnings)` | `RunRefused(reason)` | `RunRejected(issues, kind)` (one refusal and one rejection type for every kind; the rejection's `kind` is **required**, no default, and `run_failures._INVALID_CODE` maps **every** `StudioRunKind` to `plan_invalid` / `lyrics_invalid` — a test holds the map to that), so a success cannot exist without a plan; a graph that ends without an outcome, or a node reached before its input, raises `PlannerStateError` (fixed message, no data) — failed `internal_error` and refunded, logged by `exc_type`. The deadline's `TimeoutError` is caught around the graph only: a timeout from the save step is `internal_error`, never `run_timeout`. Tokens of a paid-for but unusable reply travel on `LlmOutputInvalid` / `LlmOutputTruncated` (`usage`, numbers only) and are counted on the run.
      - **Privacy in logs:** run logs carry ids, kinds, stages, model keys, token counts, durations and error codes only; an unexpected exception is logged as its type and traceback *frames* (a message can quote a statement's parameters). `error_detail` holds issue paths and codes only (or, for `content_policy_refused`, `memory_ids`: ids, never text); `RunOut` never has the request, snapshot or token counts.
      - **One executor, one handler per kind (P2a-48).** `StudioRunExecutor` owns the guarded state machine (claim, stages, deadline, metering, the atomic "save + mark succeeded", failure, refund, sweep) and **names no kind** (architecture test: no `PlanRunRequest`, no `compile_plan_graph`, no `StudioRunKind.*` literal); it is given `Mapping[StudioRunKind, RunHandler]` (`services/run_kinds/registry.py::default_handlers`, a test asserts every kind has one). A handler decodes the stored request, **loads the working documents inside the claim transaction** (they travel in memory on `ClaimedRun`; the snapshot stores ids + hashes only), runs its graph and saves its version. `run_kinds/intake.py` is the request side (`normalize`, `resolve_inputs`) and must stay free of `langgraph` (the API process imports it). Every result goes through `create_llm_version` — the one place `origin = llm` is written; `save_under_current` is the kind-neutral "under the track's current version of this kind" fallback (`parent_version_replaced`).
      - **Inputs are resolved at submit and never again (P2a-40).** Under the track lock `submit` resolves the plan (and for a revision the lyrics, whose **own** plan is the plan) and the language, and stores them as `studio_runs.inputs` (`RunInputs`, ids + a language, migration 058; SQL `NULL` for `plan` — the JSONB columns are `none_as_null=True`, or `None` would be written as the JSON value `null`; the database holds the rule: `ck_studio_runs_inputs_by_kind` = `(kind = 'plan') = (inputs IS NULL)`, `ck_studio_runs_result_by_kind` = only the kind's own result column is set; `StudioRunRepository.insert(inputs=…)` and `finish_succeeded(result_lyrics_version_id=…)` are required keywords; the 058 downgrade refuses while a non-plan run exists). A wrong or missing input is a `4xx` with no row and no charge (`plan_version_not_found`, `plan_required`, `lyrics_version_not_found`, `lyrics_required`, `document_invalid`). The claim loads **those** versions; `RunContextSnapshot.plan_version_id` / `lyrics_version_id` stay the track's *current* pair and serve only as the `lyrics` parent. `request` and `request_hash` stay "as sent" — **never hash `inputs`**, so a replay never conflicts because a pointer moved. A revision starts from lyrics that pass `normalize_lyrics` *today* (else `422`, issues prefixed `lyrics.`).
      - **A version an active run takes as input cannot be deleted (P2a-41):** `409 version_in_use_by_run` (`StudioRunRepository.active_run_uses_version`, checked by `DocumentVersionService._refuse_if_blocked` after the older refusals, under the same track lock `submit` holds). A lyrics result is tied to its plan's section ids, so there is no fallback if the input vanished — and a revision's parent is an input, so `revise_lyrics` has no `parent_version_replaced`.
      - **Hard vs soft (P2a-44).** After the call cap (`lyrics` ≤ 5, `revise_lyrics` ≤ 3) a **hard** issue (everything `validate_built_document` reports, a missing section, an unexpected / missing target) fails the run `lyrics_invalid` with **plan-section** paths (`sections[p]…`, no document was saved); a **soft** one (`syllable_range_missed`, `avoid_word_used`) succeeds with warnings whose paths index the **result document** (`sections[i].lines[j]`, P2a-49) and never carry text. Rounds are **patches** — the model replaces exactly the rejected lines, one for one, every accepted line frozen (an unexpected patch is an invalid reply, re-asked within the budget) — or one full re-draft for a structural problem. A revision checks only the lines it changed. Soft checks run only on a document that validated. **A fix round that fails at the port never discards a validated result (R1):** `except LlmError` around the round in `graphs/lyrics.py::_revise` / `graphs/revise_lyrics.py::_fix`; with only soft problems left the graph ends with that document and the warning `revision_incomplete` (always kept, last, even in a capped list — `kept_after_failed_round`), with a hard problem the port's error propagates as before; the 180 s deadline cancelling a round is still `run_timeout` (a documented limit).
      - **Counters live in `src/studio/planner/syllables.py` (`counter_for`, P2a-45):** `ru` / `uk` / `bg` vowel letters, `sr` / `hr` / `bs` vowel letters + syllabic *r*, `en` a vowel-group heuristic with ±1; a line with a digit or a word outside the alphabet is skipped (`syllable_check_skipped_lines`), another language is `syllable_check_skipped`. `avoid_words` match whole words/phrases after NFC + casefold, no stemming. The model sees 1-based lines and keys `s<n>`; the API and all paths are 0-based — converted only in `lyrics_mapping.py` (`key_of`, `line_number`, `line_index`).

    - **Artist memories (S1-P2b, migration 059; contract §12)** — structured, **selected explicitly and deterministically** (D14: no RAG, no embeddings). `MemoryService` (`src/studio/services/memory.py`) owns CRUD; **lock order is artist → memory, never the reverse**: create and un-archive lock the artist row (`StudioArtistRepository.lock`) and count the active memories under that lock, so the 200-active cap (`409 memory_limit_reached`) is a hard rule (unlike the artist cap); PATCH locks the artist, then the memory (RD8); delete takes neither and is **always allowed** (P2-M5). The list is the artist's **diary** (the only order, no `sort` parameter): `occurred_on DESC NULLS LAST, created_at DESC, id DESC` by its own keyset cursor (`encode_memory_cursor` / `decode_memory_cursor`, `src/api/schemas/pagination.py`; a cursor from another endpoint has no `occurred_on` key and is `400 invalid_cursor`); changing a memory's `occurred_on` while a client pages can move that one row across a page boundary. Every memory repository method filters the memory's own `user_id` / `product_id`, so a foreign, cross-product or unknown id is the same `404 memory_not_found`, and a caller that passes an unchecked `artist_id` reads nothing. Memory text goes to the LLM provider and nowhere else: logs carry ids and field **names** (`studio.memory_created|updated|archived|deleted`), `MemoryOut` returns text only to its owner, `RunOut` returns `memory_ids_used` (ids only).
      - **Rendering and selection live in ONE pure module, `src/studio/planner/memories.py`:** `render_memory(memory, key)` is the only place a memory becomes prompt text (each memory starts with its key, `m1 … mN` in prompt order, so the budget counts the key and a memory costs what its **position** says; pins come first at submit and at claim, so the size at submit equals the size at claim for the same pins) and the same function measures the 12,000-character budget at submit, picks the memories at claim and writes the `<artist_memories>` block (so the three cannot drift). `select_memories` takes the pins in request order, then the auto-fill candidates in P2-M2 order (`salience DESC, occurred_on DESC NULLS LAST, id`), **while each next memory fits; the first that does not ends the selection** (never skip ahead: that inverts the salience order). Limits are defined once in `src/studio/constraints.py` (`MEMORY_*`, `MAX_ACTIVE_MEMORIES_PER_ARTIST`).
      - **Pins are validated at submit** for every kind (`check_memory_pins` in `run_kinds/intake.py`, after `resolve_inputs`, under the track lock): active memory of the project artist, named once, pins alone within the budget; otherwise `422 document_invalid` (`memory_ids[i]` / `memory_not_found` | `memory_archived` | `duplicate_memory`, `memory_ids` / `no_artist` | `memories_over_budget`), nothing charged. Unknown and foreign ids are the same code. They stay in `request.memory_ids` (hashed as sent), never in `inputs`. **Selection happens at claim** (`MemoryArtistContextProvider`): a pin archived or deleted since is **skipped** and the executor adds `RunWarning("pinned_memory_unavailable", count)` first (`lead_with`); the run snapshot (v3) stores the full text of every memory used (`memories`, `unavailable_memory_ids`) and is never logged or returned.
      - **Prompts are `plan-v2` / `lyrics-v2` / `revise-lyrics-v2`:** the memory rule and the `<artist_memories>` block (right after `<artist>`) exist **only when the run has memories**; without them every message is byte-identical to v1 (a test per kind holds it). The v1 modules stay as the frozen reference. P2-M8 is enforced by the planner model (the repo has no text classifier): a memory that asks for something forbidden makes the model set `refusal = content_policy` and list that memory's key in `refusal_memories`, and the run fails `content_policy_refused` (refunded). The rule is a template, `memory_rule(memories, request_block=…)`: it names the block that carries the user's request (`brief` for `plan-v2` / `lyrics-v2`, `instruction` for `revise-lyrics-v2`, which has no brief) - a test holds each kind's rule to a block its user message really has. `refusal_memories` is on every draft Struct (required, so it is in the strict schema; the *messages* of a run without memories still never mention it); `refused(reason, keys, context.memories)` builds `RunRefused(reason, memory_ids)` **only for `content_policy`** (unknown / malformed keys and repeats dropped, prompt order kept) and `failure_of_outcome` turns it into `error_detail = {"memory_ids": [...]}` - ids only, best-effort (it may be empty, and an id can be gone by the time the UI reads it). `MemoriesNotAvailable` / `memories_not_available` no longer exist.

    - **Cast (S1-P3, migration 061; contract §14)** — people / characters with user-labelled **reference images that pin their library assets**. `studio_cast_members` → `studio_cast_references` (label, dense `position` with a **deferrable** unique, `hold_id NOT NULL UNIQUE` → the library hold: the asset lives only on the hold row and is read by a join, no second copy) and `studio_cast_looks` (+ `studio_cast_look_references`); every table carries its own `user_id`/`product_id` tied by the composite owner FK. `studio_artists.performer_cast_member_id` is an optional composite `NO ACTION` FK (`fk_studio_artists_performer`): deleting a performer is `409 cast_member_in_use`, never a silent unlink. Invariants:
      - **Every reference has exactly one hold and every `studio.cast_reference` hold has exactly one reference**, after every committed transaction (the id is generated first so the hold can name it; create / add / swap / delete are each one savepoint: hold → insert, hold → repoint → release, delete → release → re-compact). The reconciliation check lives in `tests/cast_support.py::assert_reconciled`.
      - **Locks: artist → cast member → reference/look → (assets, inside `AssetHoldService`).** Every member-level mutation locks the member `FOR UPDATE` first and counts references / looks under it, so those caps (12 / 12) are hard; the member cap (50) is soft, like artists'. The artist PATCH does not lock the cast row (the FK's `KEY SHARE` is enough); a member delete that races a performer link ends in `409` or `404`, never a 500 (the FK violation is matched by name).
      - Library errors become studio errors (`AssetNotFoundError` → `404 asset_not_found`, `AssetNotEligibleError` → `422 asset_not_eligible` with `detail.reason`). The cast never writes `library_asset_holds` itself (an architecture test), publishes no events, and gives the S4a director text-only context for selected cast members. Limits live in `src/studio/constraints.py` and on the wire Structs only; names / labels are NFC + trim + collapse and every length is re-checked after normalization (RD6).
    - **Track audio (S2a, migration 062; contract §15)** — a track's numbered **audio versions** that pin their library asset, plus audio as a library media kind. `MediaKind.AUDIO`; `MediaFormat` mp3 / m4a / wav / flac with `MediaFormat.kind` (an exhaustive `match`; `is_image` no longer means "not video" and `is_audio` exists); every caller of `media_kind_from_content_type` handles `AUDIO` explicitly (`match` + `assert_never`): audio is never a generation source (`SourceMediaKindNotSupportedError`, `422 media_kind_not_supported`), has no thumbnail and no PDQ ledger row, and is never a ComfyUI workflow's media (`NON_WORKFLOW_MEDIA_KINDS`). Upload size is per **declared** kind (`upload_size_limit_bytes(kind, settings)`, `src/core/upload_limits.py`: `MAX_UPLOAD_SIZE_MB` for images and videos, `AUDIO_UPLOAD_MAX_MB` = 80, `le=94` for audio); the route refuses a file over its kind limit **before** ingest runs and ingest re-checks it against the sniffed kind. The app-wide request cap is `Settings.max_upload_size_bytes`; only the root storage `Router` uses `Settings.upload_request_max_body_bytes` (the largest file cap + 1 MiB multipart slack). `MediaIngestor.prepare_audio` (`media_ingest/audio.py` + `service.py`) shares the **video** slots and deadline; it probes with ffprobe (never the client MIME), uses **stream copy for MP3 (frames only), M4A and WAV; lossless re-encode for FLAC (bit-identical samples)**, stripping tags, pictures, chapters and bytes outside MP3 frames, and stores facts + 1,024-bucket `int8` min/max peaks in `library_audio_profiles` (library-owned, typed CASCADE FKs, `output_id` unused until S2b), plus the **20 ms detail level** (S3a: `compute_detail_peaks`, bucket `b` = samples `[b*441//2, (b+1)*441//2)`, from the **same** PCM decode, ≤ 90,100 B, `STORAGE EXTERNAL`; `?level=detail&from_ms&to_ms` is one SELECT sliced with `substring()`, window ≤ 10 min → `422 invalid_peaks_window`, NULL → `409 peaks_not_ready`; audio stored before S3a is filled once by **`python -m src.cli.backfill_audio_peaks`**, conditional `UPDATE … WHERE detail_peaks IS NULL`); refusals are typed `422`s (`audio_format_not_supported`, `audio_has_video`, `invalid_audio`, `audio_codec_not_supported`, `audio_duration_out_of_range`); nothing logs a tag value or file name. `GET /v1/library/assets/{ref}/peaks` is one SELECT. Invariants:
      - **One hold per `studio_track_audio` row and one row per `studio.track_audio` hold**, after every committed transaction (`hold_id NOT NULL UNIQUE`; there is **no `asset_ref` column**: the asset lives on the hold row and is read by a join; `tests/track_audio_support.py::assert_audio_reconciled`). The asset is immutable (a new file is a new version); `label` and the plan / lyrics links are editable (tri-state PATCH; each link must be a version **of this track** → `404 version_not_found`, **of the right kind** → `422 version_kind_mismatch`; lyrics require a plan (`422 plan_required`) and the pair passes `check_pair_compatible` (`409 lyrics_incompatible_with_plan`); composite FKs `(version, track_id)` plus `ck_studio_track_audio_lyrics_need_plan` are the database backstops).
      - **Locks: track → audio version → (assets, inside `AssetHoldService`).** Every mutation locks the track `FOR UPDATE` first; the cap (20, `409 audio_version_limit_reached`) and the number (`next_audio_version_number`, never `max()+1`, allocated **inside** the savepoint so a refusal burns none) are taken under it. Create = one savepoint (number → hold → read the asset's `duration_ms` → insert); delete = one savepoint (row → release). The current pointer `current_audio_version_id` is a composite `(id, track_id)` FK like plan / lyrics, set through `PUT /current` (`audio_version_id`); deleting the current audio → `409 audio_version_is_current`; `TrackDetail.current_audio` is read through the pointer in **one** statement (`get_current`).
      - **Artwork reconciliation (S5a, migration 071):** after every committed transaction, each `studio.track_artwork` hold is named by exactly one track pointer with holder id = track id, and each `studio.project_artwork` hold by exactly one profile pointer with holder id = library project id; every non-null pointer names a hold of its proper kind. `tests/artwork_support.py::assert_artwork_reconciled` checks this. Artwork writes lock track or profile, then assets; replacement moves the pointer before releasing the old hold. Track delete, project disable and the library-owned `ProjectDeletionHook` release artwork holds.
      - **Track delete** collects the track's hold ids under the track lock, deletes the track (the cascade removes the audio rows, which is what frees their holds to be deleted: a hold cannot be deleted under its row), then `release`s them in the same transaction. **Document-version delete** gains a blocker: a plan / lyrics version named by an audio version → `409 version_has_audio` (`count`; one counted subquery in `deletion_blockers`, so the IntegrityError re-evaluation picks it up).
      - The studio imports neither ingest, storage nor the upload service (architecture tests), and the library and `media_ingest` import nothing from `src.studio`.
    - **Timelines (S3a, migration 063; contract §16)** — `studio_audio_timelines`: **immutable, numbered full snapshots per audio version** placing the linked plan's sections, and optionally lyric lines (and words), in time: integer ms, half-open spans, `origin` `user` (`aligner` is declared for S3b; nothing writes it, and an aligner result must never become current on its own). `src/studio/timeline.py` is pure (no `src.api` / `src.db`). Invariants:
      - **A stored timeline always validates** against its audio's duration, plan and lyrics, because none of those can change: document versions and the duration are immutable, and **S3-5 freezes the links** — a `PATCH` that would *change* `plan_version_id` / `lyrics_version_id` while any timeline exists is `409 audio_has_timelines` (`count`), checked under the locks before the new link is looked up; same-link and label PATCHes still work. Validation collects all issues (`span_out_of_range` … `word_overlap`, plus RD6 and the 128 KiB cap) into one `422 document_invalid`; a partial timeline is valid. **Line order (S3-4a)** is the position of each line's section in the **plan**, then its `line_index`: lines are in order when they are listed so **and** none starts before the one listed ahead of it. The lyrics document's own section order plays no part in timelines (one ranking function, `_line_ranks`).
      - **`is_complete` is stored** (computed once at write; its inputs never change), so `TrackAudioOut.timeline_complete` needs no decode.
      - **All four Structs set `omit_defaults=True`**: the hash (`sha256("timeline\n" + msgspec JSON)`) and stored JSONB omit defaults, so a field added later with a default never changes a stored hash (replay and `timeline_unchanged` keep working without a data migration). A change old rows cannot decode bumps `TIMELINE_SCHEMA_VERSION` with a data migration. RD7: the exact JSONB is decoded before insert.
      - **Create is idempotent** (`UNIQUE NULLS NOT DISTINCT (audio_version_id, parent_id, content_hash)`): an identical sibling replays with `200` and still applies `make_current` (default **false**); content equal to the parent's is `409 timeline_unchanged`; ≤ **50** per audio (`409 timeline_limit_reached`); numbers come from `studio_track_audio.next_timeline_number`, allocated inside the savepoint, never reused. `studio_track_audio.current_timeline_id` is a composite same-audio FK; the parent FK is composite too, both `NO ACTION`.
      - **Locks: track → audio version → timeline.** Every write resolves the audio, locks its track, then the audio row, and reads the links, pointer, cap and counter after the locks. Delete refuses the current timeline (`409 timeline_is_current`) and a parent (`409 timeline_has_children`); an audio delete (and a track delete) **cascades** every timeline.
      - **No path invents a time.** The server never seeds a timeline; the exports (`renderers/timed_lyrics.py`, `GET /v1/studio/timelines/{id}/exports/{lrc|srt}`, a pure GET reading timeline + lyrics in **one** statement) see only a `TimedLyricsProjection`: line text from the lyrics version, times from the timeline, lines in **time order** (enhanced LRC word tokens are the timeline's `WordSpan.text`, since lyrics have no word division; whitespace in a word is collapsed). Untimed lines are omitted and counted (`untimed_lines`; also `no_lyrics`, `inferred_word_timings`).
      - Logs carry ids, numbers, counts and codes: never lyric text, word text or a section label.
    - **Artist chat (S1-P2c, migration 060; contract §13)** — "interview your artist": chats and messages scoped through the artist, **a creative tool whose value is the bridges into the studio**. Nothing said in a chat is canon until the user saves it as a memory, and **the planner never reads chat** (an architecture test: `src/studio/planner` imports nothing from `src/studio/chat`). Own kill switch `STUDIO_CHAT_ENABLED` (default off, needs `STUDIO_ENABLED`; every chat route answers `404` with the guards `[studio_feature_guard, studio_chat_guard, auth_guard]`); the chat model must be an `LLM_MODELS` entry with `supports_streaming` (a **startup** error otherwise, `validate_streaming_keys`). Invariants:
      - **Sending is one transaction, the reply is a task.** `ChatService.send` locks the chat (**lock order artist → chat → message, never the reverse**; the per-user advisory quota lock comes after the chat lock; **an artist delete locks the artist and then ALL of its chats, in id order**, `StudioChatRepository.lock_for_artist` — see the next bullet), replays a known `client_message_id` (other content → `409 idempotency_conflict`), refuses a second reply in flight (`409 chat_reply_in_progress`: `uq_studio_chat_one_pending_reply` is the backstop, matched on the `IntegrityError`, never a prior `SELECT` alone), a full chat (200) and a user over their limits (`429`, counted in the DB from the usage ledger), assembles the context, then writes **both messages, the counters and the reservation in one savepoint** (`402` leaves nothing) and returns a `ChatReplyJob`. The route commits, then `dispatch` publishes and `ChatTaskSupervisor.start_reply` starts the asyncio task. The chat's request-side services never commit.
      - **No DB session across an LLM call** (applies to chat): the task holds none while it streams; **finish** and **fail** are one guarded `UPDATE … WHERE status = 'pending'` each, and **fail refunds in the same transaction, only if its update hit a row** — so exactly one charge per completed reply and exactly one refund per failed one, whichever of the task and the sweep got there first. `CancelledError` (shutdown) fails the row `server_shutdown` and is re-raised; any other task exception is logged (`studio.chat_task_crashed`: type and frames, never the message) and the row is left to the sweep.
      - **A client disconnect never stops a reply** (P2c-12): nothing in the task observes the HTTP connection or an SSE subscriber. The reply completes, is stored `complete` and **charged**; the client reads it with `GET`. Money comes back only when there is *no reply*: `llm_unavailable`, `content_policy_refused`, `reply_empty`, `reply_timeout`, `server_shutdown`.
      - **The sentinel is checked before anything is published**: `ReplyStream` holds the first 32 characters; a stripped buffer starting `⟦declined⟧` (or `finish_reason = content_filter`) is a refusal with **no delta ever published** - never "publish, then retract". Deltas are coalesced (≥ 100 ms or ≥ 200 chars; one loop, no per-delta timers) with a gapless `seq`; their concatenation is the stored text. Delta text is user-visible content: published on the owner's channel only, **never in a log, an error detail or a metric label** (`EventBus.publish` logs no payload — a test holds it; a static test holds every chat log call to ids, counts and codes).
      - **Memories only through `ArtistMemorySelector`** (`src/studio/services/memory_selection.py`, extracted from `MemoryArtistContextProvider` as a move, planner prompts byte-identical): the chat passes `pins=()`, `auto_fill=True`, the same 12,000-char budget. The window is **this chat's** last ≤ 20 `complete` messages ≤ 16,000 chars (a failed message is not history); the discography is the artist's tracks' lyrics ≤ 6,000 chars, stopping at the first track that does not fit.
      - **Memory drafts are not runs** (P2c-28): `studio_memory_drafts` + the same supervisor/sweep; `studio_runs` is untouched. The draft is the model's `MemoryDraftDraft`, checked with the **memory normalisers and limits** (RD6; a test holds `MemoryContent`'s limits to `MemoryCreate`'s), one fix call (cap 2), then `memory_draft_invalid`. A draft **creates no memory**: `MemoryCreate.from_draft_id` makes the memory `origin = chat` (`MemoryService.create` checks the draft is the caller's, `complete` and from a chat of this artist, after the artist lock); the client still sends the edited fields, and `origin` is never taken from the client.
      - **Ownership** (P2b R1, P2c-33): every chat table carries `user_id` / `product_id`, tied to its parent by a composite owner FK, and every repository query filters them; a foreign chat, message or draft is the same `404`.
      - **Deleting an artist must not cascade away paid, pending jobs (P2c remediation R1).** `ArtistService.delete` takes the artist row (`StudioArtistRepository.lock`), then every chat of the artist in one statement (`StudioChatRepository.lock_for_artist`, `FOR UPDATE ORDER BY id`: **artist → chats**), and refuses with `409 artist_busy` (`ArtistBusy`) while a reply or a memory draft of any of them is `pending` (`has_pending_reply_for_artist` / `has_pending_for_artist`), **before** the project check (so a busy artist that a project uses reports `artist_busy`). The cascade would otherwise delete the pending row that the supervisor's and the sweep's guarded `pending → failed` update (and with it the refund) hang off: the user paid and got nothing. Locking the chats is what closes the race: a send holds its chat lock until commit, so the delete waits and then sees the pending row; a send that arrives later waits on the delete and finds no chat (`404`). The precedents are `TrackService.delete` (`RunInProgress`) and `ChatService.delete` (`ChatBusy`).
      - **Hourly limits count a usage ledger, never surviving rows (P2c remediation R2).** `studio_usage` (`StudioUsage`, `StudioUsageRepository`) is append-only: one row (`user_id`, `product_id`, `kind` = `chat_message` | `memory_draft` | `run` | `suno_import` | `suno_generation`, `created_at`) per **accepted** job, written in the savepoint of the job itself (`ChatService._write_pair`, `MemoryDraftService._insert_and_reserve`, `StudioRunService._insert_and_reserve`), so a replay records nothing and a `402` rolls it back with the job. Its only foreign key is to `users`: **no FK to chats, messages, drafts, tracks or runs**, which is the point: counting those rows let send → complete → delete → repeat reset `STUDIO_CHAT_JOBS_PER_USER_PER_HOUR` and `STUDIO_RUNS_PER_USER_PER_HOUR` (which cap provider spend whatever the price, 0 bills nothing). The limit check, under the existing per-user advisory quota lock (chat's or the run's), first `purge_older_than_hour` for its kinds (chat: `chat_message` + `memory_draft`; runs: `run`), then `count_last_hour` — so an active user keeps about one hour of rows with no worker; rows of users who stop sending stay (at most one allowance) until their next request or the account's deletion. A new job that must be limited per hour joins this ledger (a new `StudioUsageKind` member), priced or not: Suno song imports count as `suno_import` (SL-8; migration 064 renamed the table from `studio_llm_usage`). Pending limits are unaffected (a pending row cannot be deleted: `ChatBusy`, `RunInProgress`, `ArtistBusy`). Migration 060 backfills the runs of the last hour so a deploy does not hand out a fresh allowance.

    - **Storyboards (S4a, migration 066; contract §19).** `src/studio/storyboard.py` validates immutable versions per audio with normalized text and exact millisecond coverage. Every mutation locks **track → audio version → storyboard**, and version numbering happens inside the insert savepoint. Each storyboard cites a complete timeline of the same audio. Its composite `NO ACTION` FK blocks timeline deletion (`timeline_has_storyboards`) and allows the audio to cascade both tables in one statement. An active director run pins its audio and timeline. `StoryboardService.create` requires the server-selected `origin` keyword. Cast is never frozen: a user's version must name existing cast (`422`), while the director's save alone passes `drop_missing_cast`, which takes out members and looks deleted while the run worked (same lookup for removal and validation, before the hash), so a paid result is kept (`cast_member_unavailable` / `cast_look_unavailable`; one counted warning per code, `join_warnings`). The director drafts in local cut, plan and cast keys. The server owns times and IDs, constructs full coverage, and saves a `director` version for user review. After merge and downbeat thinning, the cut menu inserts evenly spaced `fill` points so no gap exceeds 8 seconds; every menu time remains server-owned. The library owns normalized, replaceable analysis per asset and source (`library_audio_analyses`). Only the explicit API import fetches Suno, with the request transaction closed during the provider call. Studio reads analysis through the hold and never imports `src.integrations`. Cast snapshots are text-only and run logs carry IDs, counts and codes.

    - **Shots and takes (S4b, migration 068; contract §20; decisions S4b-1…S4b-16).** Video takes of a storyboard's shots, rendered by Wan through the ordinary generation path, one pick per shot. Invariants:
      - **The request queues; a worker sends.** `StudioTakeService` (`src/api/services/studio_takes/request.py`) never names `GenerationService` (Wan accepts a task *inside* `generate`: forty shots would be forty upstream calls in one request). A render recomputes the quote under the **track → audio** locks (`409 quote_changed`, `402`, `409 takes_queue_full` / `shot_take_limit`) and inserts `queued` rows; `StudioTakeSubmitter` sends them with a per-user in-flight cap. The price is the ordinary generation price, reserved by `generate` when a take is **sent**, never at request time.
      - **Takes carry over by fingerprint.** A take belongs to `(audio_version_id, shot_id)` and records `shot_fingerprint(storyboard, scene, shot)`: the style, aspect ratio, setting, description, camera and cast ids. It leaves out the shot's times (checked separately: the clip must be at least as long), the resolution, **the prompt sent** (an edited prompt must not orphan its own take) and the cast's reference images. Usable = same id and fingerprint, job completed with an unexpired output, long enough. Editing a shot makes only its takes stale; stale takes stay listed.
      - **Status is read through the job, never copied.** The take owns `queued` / `submitted` / `failed`-before-a-job; `job_status` comes from the join. One statement reads takes with their jobs and outputs, one reads the picks (a test counts).
      - **A pick holds its file** (`AssetHoldService`, `holder_kind = "studio.shot_pick"`, `accept = {VIDEO}`): re-pick and unpick release in the same transaction, and **every cascade releases first or in the same transaction** (a cascade runs no Python): audio delete and track delete collect `hold_ids_of_audio` / `hold_ids_of_track` and release them. The pick's take key is `NO ACTION`: a picked take cannot be deleted.
      - **Nothing paid cascades away in flight:** an audio version or track with a `queued` take, or a `submitted` one whose job is not terminal, is `409 takes_in_progress` (`StudioTakeRepository.has_in_flight_for_audio` / `_for_track`, under the same locks a render takes); a take itself is `409 take_in_progress` / `take_is_picked`. A take's video is deleted through the library's own delete (database first, then R2).
      - **Takes are hidden by a generic job flag** (`generation_jobs.hidden_from_library`): the library filters on it in the listing, the descendants list and their count, and imports nothing from the studio. `PATCH …/takes/{id} {in_library}` flips it; the owner's direct read is unaffected.
      - **The submitter's rules:** every write of a claim is guarded by `status = 'queued' AND attempts = :claimed` (a worker that lost its claim writes nothing); the send holds the take's row lock through the upstream call; references are re-resolved in their stored order (a deleted one fails the take `reference_missing`, never sent with other images than the prompt names); a throttled send is **not** a failure.
      - **`shot_prompt` run kind (S4b-11):** the "AI" rewrite of one shot's prompt on the existing run machinery. Its result is text (`studio_runs.result_text`, never a version); it does **not** hold its track (the one-active-run-per-track index excludes it) and has its own index, one active per `(track, storyboard, shot)`; ≤ 2 model calls; the server checks that every `Image N` name of the starting prompt survives (`takes.image_markers`) and the length, one revision, then `shot_prompt_invalid`. An active one pins its storyboard and audio (`409 storyboard_in_use_by_run` / `audio_in_use_by_run`).

    - **Suno link (migration 064; contract §17; decisions SL-0…SL-11)** — a user's **own** suno.com account over Suno's REST `/v0`. Generation creation alone uses Suno MCP; `src/integrations/mcp` is a generic transport and has no Suno policy. Own kill switch `SUNO_LINK_ENABLED` on top of `STUDIO_ENABLED` (`Settings.suno_link_active`); every route answers 404 via `suno_link_guard` after `studio_feature_guard`; startup fails (naming the setting) on an incomplete configuration, with no network call. Invariants:
      - **Tokens only as ciphertext** (`external_account_links`, one per user / product / provider): AES-256-GCM, a key ring (`EXTERNAL_TOKEN_KEYS` + active id), AAD `provider:user:product`, so a copied blob does not decrypt. No column holds the Suno user id, handle or name. Never logged, returned or raised.
      - **The refresh owns its transaction** (`ExternalAccountService`, the one service that does): access tokens live 15 minutes and every refresh **rotates** the refresh token, so it locks the row, re-checks under the lock (one refresh for concurrent callers), calls Suno and **commits before** the token is used; a caller's rollback loses nothing. Refresh when `< REFRESH_SKEW_S` (60) remain; a 401 forces one refresh and one retry (`call_with_token`, the one place — every Suno call goes through it); `invalid_grant` stores `reauth_required`; a transport failure leaves the row unchanged.
      - **Connect** = authenticated `POST /authorize` (returns the URL: a browser navigation carries no bearer token) + `GET /callback`, bound by a single-use `oauth:suno-link:{state}` and the `apex_oauth_tx` cookie on path `/v1/integrations/suno`; the callback **never raises** (always a 302 with a fragment). `library:read` and `download` are required, extras kept. Self-closure (soft delete, so no cascade) deletes the links **in its own transaction** and revokes after the commit (`ExternalAccountClosure`); admin deactivation keeps them.
      - **A link and a closure are serialized on the user row.** `ExternalAccountService.link` (the one writer of links) calls `UserRepository.lock_active_for_link` (`SELECT is_active, product_id … FOR SHARE`) and upserts in the **same transaction**; false → `LinkRefused`, nothing written (the callback answers `account_inactive`). Lock order: **users row → link row**; link takes `FOR SHARE`, closure's `UPDATE` holds `FOR NO KEY UPDATE`. It must not be weakened to `FOR KEY SHARE` (all the link's foreign key takes): that does not conflict with the closure's `UPDATE`, so a link could be written behind an open closure and survive it. No check of the user outside that lock counts. The refresh locks only the link row and takes no lock on the user.
      - **A grant Apex does not keep is revoked** (best effort, `ExternalAccountService.revoke` never raises). After a successful code exchange, any refusal or failure on the way to a stored link revokes the **new** refresh token: one `try` in `SunoLinkService._connect`, `except Exception` and never `BaseException` (a cancel can arrive after the commit). So `link()` must raise nothing after its commit. A re-link revokes the **replaced** token after the commit: `ExternalAccountLinkRepository.upsert` returns the replaced row, and **inserts first** (`ON CONFLICT DO NOTHING`, then lock and update) because the user's share lock does not serialize two links and two first connections find no row to lock. Closure and unlink revoke after their commits. Assumes Suno revokes per grant; verified on staging on `<date>` (an unfilled date means **not verified yet**: if revoking one token ends all the user's grants, the re-link and refused-callback revocations break a working link; the check is in the Suno link PR's deploy notes).
      - **Song import: network first, then one transaction** (`SunoSongImportService`, one of the five modules importing both `src.integrations.suno` and `src.studio`; the others are `suno_analysis.py`, `suno_cover.py` and `suno_generation/{processor,keep}.py`, and an architecture test pins the set). Read-only checks (replay, then hourly limit and audio cap) → song → **dry run** of the Suno text importer (so bad lyrics are refused before any download) → timing → audio (reuse any version of **this user** with the song's `external_ref`, else `request_download` + fetch at once + `UserContentService.upload_image`). The read-only transaction is **ended before every network call** and the upload's flush is the first write; **no Suno call after it**. Then, in one transaction: the per-user import advisory lock (**its own namespace**: it is taken before the track lock, runs take theirs after it), the replay check **again** (a double submit makes one version), the ledger row, documents, audio version, timeline. Any failure after the upload, the commit included, rolls back and `discard_object`s the file. A mapping failure **keeps** the import (`timing_status: failed`): a download may have cost a credit.
      - **Cover import: network first, then two transactions** (`SunoCoverImportService`, the fifth module importing both `src.integrations.suno` and `src.studio`). Read the owned audio version and shared import limit before network; fetch the song cover with no write transaction open. Then under the import quota lock, purge and recount the shared `suno_import` + `suno_cover_import` kinds, write the cover ledger row and upload. The route commits that first transaction before taking the track lock and setting artwork in its second transaction. A refused image remains in the library for cropping. A first-transaction failure rolls back and discards the object. No deduplication; every request stores a new upload.
      - **The download URL is never stored, logged or returned**; `SunoDownloadFetcher` sends no credentials, allows only `https` hosts under `SUNO_DOWNLOAD_HOST_SUFFIXES` (label-boundary match, no IPs) on the first URL and every redirect hop, caps at `AUDIO_UPLOAD_MAX_MB` while streaming. `httpx` / `httpcore` loggers stay at WARNING (their INFO lines are full URLs). Every Suno client refuses cookies (one pool serves all users).
      - **Wire shapes fail loud**: an unexpected shape is `suno_unavailable`, logged as the path template and decode error path only. REST and MCP refusals share `refusals.py` and map from HTTP status + machine `code` / `reason`, never message prose.
      - **The aligner timeline is never current** (`make_current=False`, `origin=ALIGNER`); the mapping (`importers/suno_alignment.py`, pure) never invents or shifts a time: an overlap or a span past the audio is dropped, and its result always passes `validate_timeline`. **A mapping that times no line is never saved** (`suno_import._saveable`, the one rule of both paths): the import answers `timing_status: "unmatched"` with its counts, the later route `422 suno_timing_unmatched` with nothing written. An empty timeline would claim the song is timed, take one of the 50 slots and freeze the audio's links (S3-5). `TrackAudioService.create(source=…)` and `TimelineService.create(origin=…)` are **required keywords**; only `suno_import.py` may name `AudioSource.suno` / `StudioTimelineOrigin.ALIGNER` (architecture test).
      - Opt-in, local-only live check of the adapter: `pytest -m live_suno tests/live/test_suno_live.py` (`SUNO_LIVE_TOKENS_FILE`; rotates and writes back the refresh token; never sends `confirm`).

    - **Suno generation (S2b, migration 065; contract §18; decisions SG-1…SG-12)** — songs made from a track's plan and lyrics on **the user's own** Suno credits; free in Apex. Own kill switch `SUNO_GENERATION_ENABLED` on top of the Suno link (`Settings.suno_generation_active`): every generation, account and voice route answers 404 via `suno_generation_guard`, and no worker runs. Startup fails unless `SUNO_DOWNLOAD_HOST_SUFFIXES` covers a generated song's download host. REST handles all Suno operations except creation, which uses the generic MCP client and the injected `SunoCreationPort`; the studio clip limit enters the adapter by constructor argument. Invariants:
      - **The request only queues.** `SunoGenerationService.submit` renders through the Suno export, refuses what Suno would refuse, and writes the generation + its usage-ledger row (`suno_generation`) in one savepoint; `submit.py` and `queries.py` import no Suno adapter (architecture test). Order: key replay (**first**: a replay writes nothing and calls no one, so it is answered even after a disconnect) → link + scope → the per-user quota lock (**its own namespace**) → replay **again** → limits (20 / hour from the ledger, 3 active) → **track lock** → render, refusals, song cap (100 per track, **counting 2 per queued generation**). Lock order: quota, then track. `request_hash` covers the track + body **as sent** (omitted `voice_id` ≠ `null`), never the resolved pair or voice.
      - **An instrumental plan takes no vocals** (a Suno voice always sings: it overrides `instrumental`): the artist's default voice is not applied, and a named voice or a `vocal_gender` is `422 suno_vocals_on_instrumental` (`detail.field`), by one rule in one place. A voice excludes `vocal_gender`. "Lyrics required" means at least one lyric line.
      - **The payload is frozen at accept** (JSONB; user text: **never logged, never returned** — only `model`, `vocal_gender`, `voice_id` are read back), so later edits change nothing that is sent.
      - **Never pay twice:** the idempotency key is `apex-sg-{generation id}` (`IDEMPOTENCY_KEY_PREFIX`, built in one place) over the frozen body; a retry (≤ 8 attempts) happens only within `SUNO_GENERATION_SUBMIT_DEADLINE_SECONDS` of the request, validated `< 86_400` (Suno keeps a key 24 h), and no call is made past it. A `409` idempotency conflict is therefore a bug (`internal_error`).
      - **No network call inside a transaction** (worker): claim (`FOR UPDATE SKIP LOCKED` + a lease for eight MCP exchange timeouts, covering one 401 refresh) commits first; every state change is a guarded `UPDATE … WHERE status AND revision`, and zero rows drops the result; events are published after the commit and carry ids, statuses and error codes only. A generation's failure is its `error_code` (`SunoGenerationErrorCode`; contract §18 lists every member, a test holds that), never a stored message or an unlisted code. The poll deadline applies even when the poll step crashes.
      - **A track with an active generation cannot be deleted** (`409 suno_generation_in_progress`, checked by `TrackService.delete` under the track lock, which `submit` takes too): a generation's songs are never cascaded away while Suno may still be making them. A finished generation's songs go with the track.
      - **Songs are candidates; only a keep downloads.** A failed generation keeps its songs (the user paid for them). "Kept" is **derived** by joining `studio_track_audio` on the Suno song id: nothing stores it (no `audio_version_id` on a song). Dismissing deletes the Apex row only.
      - **Keeping is the import** (`SunoSongKeepService` → `SunoSongImportService` with `PinnedDocuments`: the generation's versions, re-read under the track lock; a deleted one → `documents_missing`), so the credit confirmation, one-transaction write, cleanup, ledger kind `suno_import` and never-current aligner timeline are the import's. While a generation is active only a `complete` song can be kept; after it ended, one last seen unfinished is read live.
      - **Suno does not stream songs to third-party apps.** Unkept songs open on Suno at their `song_url`; a kept song plays from Apex track audio. There is no Suno stream proxy or `stream_url` field. MCP text is not general-purpose data: only the `audio-create` adapter may decode the leading JSON value of the first text block when `structuredContent` is absent; later blocks and trailing prose remain unread, and tool-error text is never read.
      - **`credits:spend` is asked for only by incremental consent** (`authorize {generate: true}`); a decline still stores the link (`#suno=connected&suno_generate=denied`) and is not revoked. `require_scope` is checked at submit and again before the worker spends.
      - Opt-in **paid** live proof: `SUNO_LIVE_PAID=1 SUNO_LIVE_TOKENS_FILE=… pytest -m live_suno tests/live/test_suno_generation_live.py` (spends the account's generation credits; never confirms a download). It stores redacted `live_mcp_create_ok`, `live_mcp_create_conflict`, `live_mcp_create_mixed_mode`, and `live_mcp_ui` evidence; fixture summaries retain key names and value types, not answer text or URLs.

    - **Suno text remediation (S2c, migration 067).** Plan documents are schema v3: `suno` holds a user prefill (`model`, user-set `vocal_gender`, controls) and is never applied by generation unless the client submits controls. The song-detail route passes the caller's own Suno text/options through without storing or logging it. Suno WAV downloads use the configured format with a per-song measured size fallback to MP3. Planner runs enforce Suno box limits on their generated drafts; typed versions and exports keep full text and report sizes.

18. **Shared LLM layer (`src/llm`)** — every chat-model call goes through `src/llm`; nothing else talks to a model provider. The package imports only the standard library, `httpx`, `msgspec`, `structlog`, `pydantic` and `src.core`, and **never** `src.studio`, `src.api`, `src.db` or `src.workers` (architecture test: `tests/unit/llm/test_llm_architecture.py`); it names no consumer, no vendor and no model id. Consumers depend on `src.llm.port` (`StructuredLlmPort`, the streaming `ChatLlmPort` with `TextDelta` / `StreamEnd`, `LlmMessage`, the `Llm*` errors) and are handed a ready port; only wiring (`src/api/dependencies/common.py`) and the studio executor's constructor see `LlmModelRegistry` / `LlmClientFactory`.
    - **One registry, many consumers:** `LLM_MODELS` (key → entry; `api_key_env` is the NAME of an env var) and `LLM_DEFAULT_MODEL` are shared. A consumer that routes work to models keeps its **own** routing setting of registry keys (the studio's is `STUDIO_LLM_MODEL_BY_KIND`) and checks it with `validate_model_keys(setting, keys, entries)`; the registry has no per-consumer methods.
    - **Startup:** the *shape* of `LLM_MODELS` is validated whenever it is non-empty, whatever is enabled. API keys are read from the environment, and the registry and the one HTTP client are built, **only when `Settings.llm_required`** (a feature that calls a model is switched on; a new such feature joins that property), so a disabled feature never blocks boot on a missing key. A feature that is on needs a usable registry or startup fails naming the setting.
    - **Adapter rules:** request and response text is never logged and never put in an exception (log event `llm.call`: registry key, status, duration, token counts, attempt). **Streamed text never holds U+0000:** the adapter removes it from each chunk before it becomes a `TextDelta` and skips a chunk left empty (so only real text counts as delivered); structured replies are not touched — the studio walker refuses theirs. In `json_object` mode the schema instruction is part of the **leading** system message (a system message is never appended after the conversation); the caller's messages are never mutated. An unusable reply carries its token usage (numbers only) on the error.
    - **No assertions in guarded code:** no `assert` statement and no `raise AssertionError` in `src/llm/**`, `src/studio/planner/**`, `src/studio/services/run*.py`, `src/studio/services/run_kinds/**`, `src/studio/run_*.py`, `src/workers/studio_run.py`, and the artist chat (`src/studio/chat/**`, `src/studio/services/chat*.py`, `src/workers/studio_chat.py`) — those run under broad `except Exception` guards, where an assertion would be reported as an ordinary `internal_error` run failure (and vanishes under `python -O`). Make the invariant part of the type (tagged unions, required fields) or raise a named error (`PlannerStateError`). Enforced on the syntax tree in `tests/unit/studio/test_architecture.py`.
19. **`src/integrations/` is the home of third-party APIs and imports no app layer** — each package is an adapter to one outside service: it imports only the standard library, `httpx`, `msgspec`, `structlog`, `cryptography` and `src.core`, **never** `src.studio`, `src.api`, `src.db` or `src.workers`, and the studio never imports it (architecture tests: `tests/unit/test_integrations_architecture.py`, `tests/unit/studio/test_architecture.py`). It returns its own value types (never wire Structs), keeps user text out of `repr`s and errors, and the application code joining it to Apex lives in `src/api/services` (wiring in a dependency module of its own, e.g. `src/api/dependencies/suno.py`). What both sides must share (tokens, the refusal errors, the client-facing error base) lives in `src/core/external_providers.py`.
20. **MCP and the OAuth server** (`src/oauth_server`, `src/api/mcp`, `src/api/services/mcp`, `src/api/routes/mcp_{oauth,connect}.py`, migration 069; contract `docs/contracts/mcp-connect-contract.md`). An MCP client connects to `{API origin}/mcp` and signs in through our own OAuth 2.1 server; one read-only tool today, `get_account`. Invariants:
    - **Invisible when off (D2″):** served only when `MCP_ENABLED`, the product has the `mcp` feature (`vex` and `synthara` do) and `API_PUBLIC_URL_{PRODUCT}` is set; an MCP or OAuth path on any other `Host` is **404** (`mcp_feature_guard`; `ProductMiddleware` answers the same for a host of no product). A bad configuration fails startup (`validate_mcp_config`).
    - **URL rule:** issuer = `API_PUBLIC_URL_{P}`, resource = `{issuer}/mcp`, consent page = `APP_URL_{P}` + `MCP_CONSENT_FRONTEND_PATH`; built once in `McpEndpoints`, **never from a request header**.
    - **Import rule (D13):** `src/oauth_server` imports only the standard library, `msgspec`, `structlog` and itself (architecture test). The host reaches it through `ports.py`; its *tenant* is a product id and its *subject* a user id. It never commits.
    - **One protocol version (D12):** only `2026-07-28` is targeted: no session store, no version filter. An unauthenticated probe naming an older `MCP-Protocol-Version` still gets the 401 challenge.
    - **Storage (D14):** clients, grants and token digests in PostgreSQL; pending authorizations (10 min) and codes (60 s) in the operational Redis pool, single use by `GETDEL`. Tokens, codes, verifiers and `state` are never stored or logged in the clear; client ids are logged as their first 8 characters.
    - **A token lives only as long as its grant:** revoking a grant ends everything it issued. A refresh is one conditional `UPDATE`; presenting a spent refresh token revokes the grant (so does the loser of two concurrent refreshes), and the `RefreshReused` that reports it must be **committed**.
    - **Ending sessions ends connections:** `SessionTerminationService.terminate_all` revokes every grant; `create_grant` locks the user row `FOR SHARE` and refuses a code approved at or before the revocation epoch.
    - **OAuth endpoints answer RFC bodies**, never `ErrorEnvelope`; nothing is sent to a redirect URI before the client and the URI are both validated. The consent page's `verified` comes from the redirect URIs (`known_clients.py`), never the client's name. `http_exception_handler` forwards `exc.headers`: the `WWW-Authenticate` challenge depends on it.
    - **Adding an MCP tool:** put its handler in `src/api/mcp/tools/` and decorate it with `mcp_read_tool`; add its read method to `StudioCatalogService` and keep SQL in owner-scoped repositories.
    - Update `docs/contracts/mcp-tools-contract.md` with the arguments, output and error semantics.
    - Register Studio tools through `mcp_tool_handlers(settings)`; `get_account` remains available when Studio is disabled.
    - Keep result schemas descriptive because the MCP client reads their `outputSchema`.
    - `tests/unit/mcp/test_tool_registry.py` (C15) must pass for the handler guards, metadata, and page DTOs.

---

## Common Commands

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

## Database Conventions

- **Async migrations** — `alembic/env.py` uses `async_engine_from_config` + `asyncio.run()`
- **Migration naming** — sequential IDs: `001_initial_migration.py`, `002_add_auth_tables.py`
- **UUIDs as primary keys** — `PG_UUID(as_uuid=True)` everywhere
- **Timestamps** — `DateTime(timezone=True)` with `server_default=text("CURRENT_TIMESTAMP")`
- **Composite indexes** — defined in `__table_args__` tuples
- **Soft patterns**: `FOR UPDATE SKIP LOCKED` for job queue assignment (prevents race conditions)

### Models

| Model | Table | Purpose |
|-------|-------|---------|
| `User` | `users` | User accounts with auth, admin flag; `preferred_billing_account` stores personal/enterprise preference |
| `RefreshToken` | `refresh_tokens` | JWT refresh token rotation |
| `GenerationJob` | `generation_jobs` | Job queue: status tracking, prompts, analytics; `source_job_id`, `source_output_id`, `input_image_id` for lineage; `hidden_from_library` (068): a generic flag, the library listing, lineage, descendants and counts leave the outputs of such a job out and never learn why |
| `UserImage` | `user_images` | Uploaded input images metadata |
| `GenerationOutput` | `generation_outputs` | Generated output images metadata |
| `TokenAccount` | `token_accounts` | Token balance accounts (personal or enterprise) |
| `TokenTransaction` | `token_transactions` | Append-only token ledger (debits, credits, refunds) |
| `PricingRule` | `pricing_catalog` | Token cost catalog: flat `token_cost`, per-input `input_token_cost`, per-video-second `per_second_token_cost`, optional `video_resolution` |
| `Payment` | `payments` | Stripe payment records |
| `Organization` | `organizations` | Teams with shared token accounts |
| `OrganizationMember` | `organization_members` | Org membership + roles (owner/admin/member) |
| `IdempotencyKey` | `idempotency_keys` | Request deduplication; stores cached responses; scoped to `(user_id, product_id, key)` |
| `GpuSession` | `gpu_sessions` | Vast.ai GPU node lifecycle; health reconciler marks unreachable sessions as `stale`; future billing will add cost columns |
| `HealthSnapshot` | `health_snapshots` | Persisted health check results; written by `HealthSnapshotWorker` every `HEALTH_SNAPSHOT_INTERVAL_SECONDS`; no `product_id` (global); queried by `GET /v1/admin/health/history` |
| `PushSubscription` | `push_subscriptions` | Web Push endpoint + keys (`p256dh`/`auth`); `endpoint` unique — upsert reassigns ownership on shared-device/account-switch |
| `LibraryAssetMetadata` | `library_asset_metadata` | Per-asset favorite/display_title/project_id; polymorphic (`asset_type` + `asset_id`, no FK) over `user_images`/`generation_outputs`; rows created lazily on first mutation |
| `LibraryProject` | `library_projects` | User-created grouping; one project per asset (nullable FK on `LibraryAssetMetadata`, `ON DELETE SET NULL`); name unique case-insensitively per owner |
| `LibraryTag` | `library_tags` | User-created tag; name unique case-insensitively per owner |
| `LibraryAssetTag` | `library_asset_tags` | Many-to-many join: one asset tagged with one tag; polymorphic like `LibraryAssetMetadata`; `ON DELETE CASCADE` from `LibraryTag` |
| `UserIdentity` | `user_identities` | OAuth subject link: `(product_id, provider, subject)` unique, one per `(user_id, provider)`; no email stored; deleted on self-closure, kept on admin deactivation |
| `FeedbackReport` | `feedback_reports` | In-product problem report: category/status (`open → in_progress → resolved \| dismissed`, terminal-once `resolved_at`/`resolved_by`), user text, optional `job_id` + polymorphic asset ref (no FK); `user_id`/`job_id`/`resolved_by` `ON DELETE SET NULL` so reports survive purges. Contract: `docs/contracts/feedback-contract.md` |
| `McpOAuthClient` | `mcp_oauth_clients` | A dynamically registered public OAuth client (MCP, migration 069), per product; `client_id` unique; 1–5 `redirect_uris`; `last_authorized_at` NULL = never used, swept |
| `McpOAuthGrant` | `mcp_oauth_grants` | One user's approval of one client ("a connected app"); partial unique one live grant per `(user_id, client_pk)`; `refresh_expires_at` moves with each rotation; `revoked_at` + `revoked_reason`; `ON DELETE CASCADE` from `users` and the client |
| `McpOAuthToken` | `mcp_oauth_tokens` | The **digest** of an access or refresh token; `rotated_at` marks a spent refresh token; no revoked flag (the grant's decides); `ON DELETE CASCADE` from the grant |
| `StudioSunoGeneration` | `studio_suno_generations` | A Suno generation job (S2b, migration 065): `queued → submitted → succeeded \| failed`, `queued → failed`, guarded `UPDATE`s bump `revision`; composite owner FK to the track (`CASCADE`); `payload` (the frozen request, user text), `UNIQUE (user_id, idempotency_key)`; plan / lyrics pins `ON DELETE SET NULL`; `error_code` set exactly when `failed`, `suno_code` Suno's machine code; `lease_until` / `next_attempt_at` / `attempts` drive the worker |
| `StudioSunoSong` | `studio_suno_songs` | A song a generation made: composite `(generation_id, track_id)` FK (`CASCADE`), `position`, `external_ref` (unique per owner), status `pending` / `streaming` / `complete` / `error`, title, duration, image and page URLs. No audio, no download URL, and no link to the audio version it was kept as (derived by join) |
| `ExternalAccountLink` | `external_account_links` | A user's connected third-party account (Suno link, migration 064): `UNIQUE (user_id, product_id, provider)`, both tokens as AES-256-GCM ciphertext with the `key_id` that sealed them, `access_expires_at`, `status` (`active` / `reauth_required`), `scopes` as granted; `ON DELETE CASCADE` from `users`, and deleted explicitly on self-closure; no provider user id or name |
| `LegalAcceptance` | `legal_acceptances` | Append-only legal events: one row per ACCEPT/WITHDRAW of one document version (`content_sha256`, IP, UA, source); CHECK: ACCEPT requires a hash; `ON DELETE CASCADE` from `users` only |
| `StudioArtist` | `studio_artists` | Reusable artist persona; name unique case-insensitively per owner; `suno_voice_id` is the default voice of Suno generations (065, format CHECK only); `style_tags`/`global_avoid` are exportable, `persona`/`voice_notes`/`aesthetic_references` are planner-only and never exported |
| `StudioArtistMemory` | `studio_artist_memories` | An episode of an artist's fictional life (S1-P2b, migration 059): mutable; carries its own `user_id` / `product_id` like every studio table, and a composite FK `(artist_id, user_id, product_id) → studio_artists (id, user_id, product_id)` (`ON DELETE CASCADE`; the target is `uq_studio_artists_id_owner`) makes a memory whose owner differs from its artist's unrepresentable — every repository query filters the memory's own scope; `status` (`active` / `archived`) and `origin` (`user` / `chat`) are CHECKs from their enums; `themes` / `imagery` are varchar arrays (the service's length check is the only guard against silent truncation); never exported, never in a renderer projection |
| `StudioProjectProfile` | `studio_project_profiles` | 1:1 studio extension of `library_projects` (PK = `library_project_id`, `ON DELETE CASCADE`); release kind, artist (`NO ACTION` FK → 409 `artist_in_use`), concept |
| `StudioTrack` | `studio_tracks` | Ordered track (deferred unique `(project, position)`); per-kind version counters (never reused); `current_plan/lyrics_version_id` as composite same-track FKs; tracks → profile is `NO ACTION` |
| `StudioDocumentVersion` | `studio_document_versions` | Immutable plan/lyrics snapshot (JSONB, `schema_version`, `content_hash`); tree via composite `(parent, track, kind)` FK; lyrics carry `based_on_plan_version_id`; `UNIQUE NULLS NOT DISTINCT (track, kind, parent, hash)` makes create idempotent |
| `StudioRun` | `studio_runs` | Planner run (an LLM job; kinds `plan` / `lyrics` / `revise_lyrics` / `storyboard` / `shot_prompt`; a `shot_prompt` run writes `result_text`, never a version, and does not hold its track): `queued → running → succeeded \| failed`, `queued → cancelled`; terminal-once guarded `UPDATE`s bump `revision`; `UNIQUE (user_id, idempotency_key)`, partial unique `uq_studio_runs_one_active_per_track`; `request` / `context_snapshot` hold user text (never logged or returned); `inputs` (ids + language, resolved at submit; SQL `NULL` exactly for `plan`; no FK on purpose) is what the run works on; results point at versions `ON DELETE SET NULL`; cascades with the track |
| `LibraryAssetHold` | `library_asset_holds` | A pin on a library asset by an opaque holder (S1-P3, migration 061): exactly one of `upload_id` / `output_id` (CHECK) as typed FKs **`ON DELETE NO ACTION`** (the database refuses to delete a held asset; a user hard-delete still cascades), `holder_kind` (namespaced, e.g. `studio.cast_reference`) + `holder_id`; partial uniques `(upload_id\|output_id, holder_kind, holder_id)` double as the `EXISTS (hold)` indexes; the library never imports the holder's context |
| `StudioCastMember` | `studio_cast_members` | A cast member (S1-P3): `name` unique per owner case-insensitively (`lower(name)`), `description`, `appearance` (≤ 320, a prompt fragment from S4); `uq_studio_cast_members_id_owner` is the target of the composite owner FKs and of the artist's performer link |
| `StudioCastReference` | `studio_cast_references` | A labelled reference image: composite owner FK to the member (`CASCADE`), `label` unique per member (`lower(label)`), dense `position` (`UNIQUE … DEFERRABLE INITIALLY DEFERRED`), `hold_id NOT NULL UNIQUE` FK → `library_asset_holds` (`NO ACTION`): the asset is read through the hold |
| `StudioCastLook` | `studio_cast_looks` | A named subset of a member's references; `name` unique per member (`lower(name)`); may end up empty when its references are deleted |
| `LibraryAudioProfile` | `library_audio_profiles` | Probed facts (`codec`, `sample_rate_hz`, `channels`, `bit_rate`) and the 2,048-byte waveform peaks of one stored audio asset (S2a, migration 062); library-owned, exactly one of `upload_id` / `output_id` (CHECK) as typed **`ON DELETE CASCADE`** FKs with a partial unique each; `duration_ms` is the asset row's own column. S3a (063): `detail_peaks` (`bytea`, `STORAGE EXTERNAL`, one `int8` min/max per 20 ms, even and ≤ 90,100 B by CHECK) + `detail_peaks_version`, both NULL until computed (CHECK: together) |
| `LibraryAudioAnalysis` | `library_audio_analyses` | Normalized cached bpm, meter, key, beats, section spans, drop counts and partial status, keyed by typed library asset and source (`suno` / `apex`). The asset FKs cascade. |
| `StudioShotTake` | `studio_shot_takes` | One video take of a storyboard shot (S4b, migration 068): owned by `(audio_version_id, shot_id)` (composite owner FK, `CASCADE`), `fingerprint` of what the shot showed, `status` `queued → submitted \| failed` (everything after `submitted` is the job's own status, read through the join), `job_id` `ON DELETE SET NULL` (a take whose job went away reads `expired`), the exact `prompt` + `prompt_source`, `mode` `r2v \| t2v`, `reference_ids` in prompt order, `attempts` (the claim generation), `next_attempt_at` / `lease_expires_at` for the submitter; user text: never logged |
| `StudioShotPick` | `studio_shot_picks` | The take chosen for a shot: `UNIQUE (audio_version_id, shot_id)`, composite `NO ACTION` FK to the take (a picked take cannot be deleted), `hold_id` → the library hold on the take's file (`holder_kind = studio.shot_pick`, released by every path that removes a pick) |
| `StudioStoryboard` | `studio_storyboards` | Immutable version per audio, with same-audio parent and timeline keys, `user` / `director` origin, content hash and coverage. `StudioTrackAudio` gains `next_storyboard_number` and `current_storyboard_id`. `StudioRun` gains `result_storyboard_id` with `ON DELETE SET NULL`. |
| `StudioAudioTimeline` | `studio_audio_timelines` | An immutable realized timeline of an audio version (S3a, migration 063): composite owner FK to the track (`CASCADE`), `(audio_version_id, track_id)` → `studio_track_audio` (`CASCADE`), `(parent_id, audio_version_id)` self-FK (`NO ACTION`), `version_number` from the audio's counter (unique per audio), `origin` CHECK (`user` / `aligner`), `content` JSONB + `schema_version` + `content_hash`, `is_complete`; `UNIQUE NULLS NOT DISTINCT (audio_version_id, parent_id, content_hash)`; `studio_track_audio` gains `next_timeline_number` and the composite `current_timeline_id` pointer |
| `StudioTrackAudio` | `studio_track_audio` | A numbered audio version of a track (S2a): composite owner FK to the track (`CASCADE`), `hold_id NOT NULL UNIQUE` → `library_asset_holds` (`NO ACTION`; the asset is read through the hold, there is no `asset_ref`), `origin` CHECK (`upload` / `suno`; `external_provider` + `external_ref` set exactly for `suno` by `ck_studio_track_audio_external`, partial index `ix_studio_track_audio_external` for reusing a song's file), optional composite `(plan_version_id, track_id)` / `(lyrics_version_id, track_id)` links to `studio_document_versions` (`NO ACTION`), `duration_ms` snapshot; `UNIQUE (track_id, version_number)` and `(id, track_id)` (the target of `studio_tracks.current_audio_version_id`) |
| `StudioCastLookReference` | `studio_cast_look_references` | Join `(look_id, reference_id)` + `cast_member_id`; both FKs are composite (`(look_id, cast_member_id)` → `studio_cast_looks`, `(reference_id, cast_member_id)` → `studio_cast_references`, `ON DELETE CASCADE`), so a look can only link its own member's references — the service check yields the `422`, the FKs are the backstop |
| `StudioArtistChat` | `studio_artist_chats` | A conversation with an artist (S1-P2c, migration 060): carries its own `user_id` / `product_id`, tied to its artist by the composite owner FK `(artist_id, user_id, product_id)` (`ON DELETE CASCADE`); `message_count` (CHECK ≤ 200) and `next_position` are counters under the chat lock; `updated_at` = last message (a rename leaves it) |
| `StudioArtistChatMessage` | `studio_artist_chat_messages` | A chat message; owner FK to the chat; `UNIQUE (chat_id, position)`, `UNIQUE (chat_id, client_message_id)`; **partial unique `uq_studio_chat_one_pending_reply`** (one `pending` artist message per chat); a user message is born `complete`; an artist message `pending → complete \| failed`, terminal once (guarded `UPDATE`, `revision`); CHECKs tie role/status/price/error/finished; holds chat text — never logged |
| `StudioMemoryDraft` | `studio_memory_drafts` | An LLM job turning one message into a memory draft (the chat's own table, **not** a `studio_runs` kind); owner FKs to the message and the chat; `UNIQUE (user_id, idempotency_key)`, partial unique one `pending` per source; `draft` JSONB (`none_as_null`) set exactly when `complete` |
| `StudioUsage` | `studio_usage` | Append-only ledger of accepted, hourly-limited studio jobs: priced LLM jobs and Suno song/cover imports (S1-P2c remediation R2, migration 060; renamed from `studio_llm_usage` by 064): `user_id` (the only FK, `ON DELETE CASCADE`), `product_id`, `kind` (`chat_message` / `memory_draft` / `run` / `suno_import` / `suno_generation` / `suno_cover_import`, CHECK from `StudioUsageKind`), `created_at`; song and cover imports share `SUNO_IMPORTS_PER_USER_PER_HOUR`; index `ix_studio_usage_window (user_id, product_id, kind, created_at)`; the hourly limits count it (a delete of a chat, track or run cannot reset them); purged per user, under the quota lock, past one hour; holds no text |

---

## Background Workers

All periodic background loops (token cleanup, Aisha/Grok job polling, GPU provisioning, orphan/billing reconciliation, health snapshots) subclass `PeriodicWorker` (`src/workers/base.py`), which owns the uniform lifecycle: `start()`/`stop()` with graceful drain, jittered sleeps, a heartbeat (`last_tick_at`/`last_tick_duration_ms`), and an optional Redis-backed leader lease (`LeaderLease`, same file) so only one process ticks in multi-worker Granian deployments. Business logic stays in each worker's `run_once()`; constructor DI signatures are unchanged (no service-locator).

- **Leader lease**: owned (per-instance token, `SET NX EX` acquire + compare-and-swap renew/release), TTL = `max(3 × interval, 90s)`, key `{environment}:worker:{name}:lease` (built by `lease_key()`, `src/workers/base.py` — single construction site, namespaced by `Settings.environment` so staging and production can never elect a shared leader). Fails CLOSED on Redis errors: a process that cannot verify its leadership does not act as leader, except within a short post-renewal grace window where its key is provably still live in Redis. Fail-open would let any process with a broken Redis connection promote itself to leader of every worker at once — the failure mode this design prevents. The lease namespacing does not extend to the rest of the Redis keyspace (pub/sub channels, `rate_limit:`, `sse_ticket:`, etc. are still global) — see the `LeaderLease` docstring.
- **Redis deployment invariant**: every environment (development, staging, production) runs its own Redis container; there is no shared Redis today and none is planned. This is why the lease/keyspace namespacing above is defensive rather than load-bearing — see `src/core/redis.py`'s module docstring. Do not consolidate environments onto one Redis instance; keys and pub/sub channels are deliberately unnamespaced outside the lease prefix.
- **Two Redis connection pools** (`src/core/redis.py`): the default pool (`init_redis_pool`/`get_redis_client`, bound by `Settings.redis_max_connections`, default 50) serves only short-lived operations — token revocation, worker leases, SSE ticket lookups. The SSE pool (`init_sse_redis_pool`/`get_sse_redis_client`, bound by `Settings.redis_sse_max_connections`, default 500) is dedicated to `EventBus.subscribe`, which holds one connection per connected SSE client for the life of the stream. They're isolated because redis-py raises `ConnectionError` (a `RedisError`) on pool exhaustion rather than blocking — a shared pool exhausted by SSE load would push `TokenRevocationService.is_revoked` into its fail-open branch (silently accepting revoked JWTs) and `LeaderLease` into its fail-closed branch (stalling every worker). Both pool bounds multiply by `ASGI_WORKERS` per host — check against Redis `maxclients` before raising either. `init_redis_pool`/`init_sse_redis_pool` are idempotent for a repeat call with the same URL and raise on a repeat call with a different URL (re-initializing would silently orphan the previous pool's connections).
- **Rate limiter failure posture**: `RateLimitMiddleware` (`src/api/middleware/rate_limit.py`) fails OPEN on Redis storage errors from `limiter.hit()`/`get_window_stats()` — logs `rate_limit.storage_error` at `warning` and lets the request through with no `X-RateLimit-*` headers, rather than 500ing login/register/content-cookie. This matches `TokenRevocationService.is_revoked`'s established fail-open posture for the same dependency (rate limiting is abuse control, not authorization). The rate limiter uses its own independent Redis client (`limits.aio.storage.RedisStorage`, not the pools above) but is configured with the same `Settings`-derived socket timeouts so it can't stall the auth path waiting on a hung backend.
- **`WORKER_MODE`** (env, `Settings.worker_mode`): `all` (default) starts every worker alongside the API; `api_only` starts none, for a process that only serves HTTP while workers run elsewhere. `asgi_workers > 1` with `WORKER_MODE=all` requires `REDIS_URL` (enforced by a `Settings` startup validator) — without it every Granian process would run every worker with no leader election.
- **Liveness**: `WorkerHeartbeatChecker` (`src/api/services/health/checkers/workers.py`, category `ComponentCategory.workers`) reports a worker stale if it's running, holds the leader lease, and hasn't ticked within `max(3 × interval, 120s)` (with a startup grace period for workers that haven't ticked yet). Non-leader and stopped workers are never reported stale. Registered into the same `HealthCheckRegistry` surfaced at `/v1/admin/health`.
- **Async video workers** (`AsyncVideoJobWorker`, `src/api/services/video_jobs/worker.py`): one instance **per provider**, each with its own name (lease key), interval, concurrency semaphore and settings, built from the provider's `AsyncVideoJobService`. Grok's is `grok_video_poller` (name is byte-for-byte stable — it feeds the lease key; also runnable standalone via `python -m src.workers.grok_video`); Wan's is `alibaba_video_poller` (`WAN_VIDEO_*` settings, standalone `python -m src.workers.wan_video`). A standalone process shares the lease with its in-process twin, so running both is safe. **Poller defaults:** `GROK_VIDEO_WORKER_IN_PROCESS` / `WAN_VIDEO_WORKER_IN_PROCESS` default to `true` (opt-out only when a standalone worker polls): without a proactive poller a job nobody reads never settles. The receipt reconcilers are started by `_start_video_lifecycle_workers` (`dependencies/common.py`) whenever workers run and the provider is configured, **independently of the poller flag**; `build_receipt_reconciler_worker` is the one construction site (in-process and standalone). Each worker polls only its own provider's jobs (`JobRepository.list_pending_video_jobs(provider=…)` — `provider` is required; the polled types are every `GenerationType` with video output). Completion is shared: `RemoteVideoMaterializer` owns the finalization claim, R2 materialization and crash reconciliation for every provider. Provider outputs have their **own** byte budget (`MEDIA_INGEST_PROVIDER_VIDEO_MAX_MB`, default 200): the materializer streams the download and aborts above `max_output_bytes`, and prepares it with a separate `MediaIngestService` built by `build_provider_video_ingest_service` (user uploads keep `MAX_UPLOAD_SIZE_MB`; both services share one pair of admission semaphores, so ffmpeg concurrency stays a single per-process budget). Grok still emits a legacy fabricated 50 % progress while running (`running_progress_pct`); new providers must use `None`.
- **Accepted-task receipts** (`src/api/services/video_jobs/receipts.py`, `reconciler.py`, table `accepted_task_receipts`, migration 053): a provider accepts an async video task *inside* the open request transaction, so a later failure/rollback would leave a billable upstream task nobody references. Both `WanJobService` and `GrokJobService.start_video_job` call `record_acceptance()` right after acceptance: the task id is inserted and committed on a **dedicated small pool** (`receipt_db`, `VIDEO_TASK_RECEIPT_DB_*` — never the request pool), then the request transaction `DELETE`s the row under `READ COMMITTED`, holding its lock until commit/rollback. A commit removes the receipt with the job; a rollback leaves an unlocked `pending` orphan. `job_id` has no FK on purpose. The per-provider `AcceptedTaskReconcilerWorker` (`alibaba_video_receipts` / `grok_video_receipts`, `RECEIPT_RECONCILER_NAME`) reads with `FOR UPDATE SKIP LOCKED`, so it can never touch an in-flight request, and **observes first, then acts**: `cancelled` (upstream `CANCELED`, or `PENDING` → cancel) or `absorbed` (anything else; Grok has no cancel). The reconciler absorbs only on a compensator's `permanent_errors` (a provider answer retrying cannot change); any other exception (a bug) leaves the receipt `pending` and is retried loudly. **Orphans are cancelled or absorbed, never charged** — the reconciler imports nothing from billing and writes no ledger row. A post-acceptance failure inside the job service also cancels immediately (`cancel_orphan_immediately`: rolls the request back first, since it holds the receipt's row lock). A receipt that cannot be written never fails the request: `video_receipt.unrecorded` (ERROR) + `video_task.receipt_unrecorded` ops alert with the task id. `receipts` and `compensator` are **required** constructor args of both job services. `GenerationService`/routes know nothing about receipts. The standalone `src.workers.*_video` processes run the reconciler too (same lease as the in-process twin). The reconciler runs wherever workers run, independently of the poller.
- **Studio run worker** (`StudioRunWorker`, `src/workers/studio_run.py`; name `studio_run`): leader-leased like the others; each tick sweeps `running` runs past their lease (`run_timeout` + refund), claims up to the free slots (`STUDIO_RUN_MAX_CONCURRENT`) and **starts** one task per run without awaiting it, so `run_once` returns quickly. Losing the lease does not stop in-flight runs (every write is guarded by status); on shutdown it drains in-flight runs for the base class's budget and the next sweep fails the rest. Started only when `Settings.studio_runs_active`, workers are on and `STUDIO_RUN_WORKER_IN_PROCESS`. A failing tick raises a `StudioRunTickError` carrying only the cause's type.
- **Suno generation worker** (`SunoGenerationWorker`, `src/workers/suno_generation.py`; name `suno_generation_poller`, leader-leased; standalone `python -m src.workers.suno_generation` on the same lease): each tick (`SUNO_GENERATION_POLL_INTERVAL_SECONDS`) `SunoGenerationProcessor.tick` submits the due `queued` rows, then polls the due `submitted` ones, each batch concurrently, and waits for them. Nothing else submits, so `SUNO_GENERATION_WORKER_IN_PROCESS=false` only with a standalone worker. A row whose handling crashes comes back when its lease runs out. Started only when `Settings.suno_generation_active` and workers are on; stopped before the Suno HTTP clients close. A failing tick raises a `SunoGenerationTickError` carrying only the cause's type.
- **Studio take submitter** (`StudioTakeWorker`, `src/workers/studio_take.py` + `StudioTakeSubmitter`, `src/api/services/studio_takes/submitter.py`; name `studio_take_submitter`, leader-leased; standalone `python -m src.workers.studio_take` on the same lease, which builds its own Wan-only generation stack): each tick (`STUDIO_TAKE_SUBMIT_INTERVAL_SECONDS`) fails takes queued past `STUDIO_TAKE_QUEUE_DEADLINE_SECONDS` (`submit_timeout`), **claims** due `queued` takes in one short transaction under a global advisory lock (oldest first; at most `STUDIO_TAKES_IN_FLIGHT_PER_USER` in flight per user, a leased-but-queued take counting as in flight; each claim leases the take and bumps `attempts`, the claim generation every write of it is guarded by) and sends each **in its own transaction** through `GenerationService.generate(defer_commit=True)`: the job, its reservation, the accepted-task receipt, `hidden_from_library` and the take's link are one commit. Throttled (`RateLimitExceededError`, provider `RATE_LIMITED`) stays queued with `min(15·2^(attempts−1), 300)` s backoff; a permanent refusal fails only that take; an unexpected error is retried and ends `internal_error` after 5 claims. A crash after Wan accepted a task is the receipt reconciler's (cancelled or absorbed, never charged). Started whenever `STUDIO_ENABLED`, workers run and `STUDIO_TAKE_WORKER_IN_PROCESS`; a failing tick raises `StudioTakeTickError` carrying only the cause's type.
- **Studio chat supervisor and sweep** (S1-P2c): replies and memory drafts are written by **asyncio tasks in the API process**, owned by the `ChatTaskSupervisor` DI singleton (`src/studio/chat/supervisor.py`; built in `init_services` when `Settings.studio_chat_active`, whatever `WORKER_MODE`, and **not** a `PeriodicWorker`): a request commits its rows, then `ChatService.dispatch` publishes and hands over a job; no DB session is open while the model streams. `shutdown()` (in `shutdown_services`, before the pool and the LLM client close) cancels every task, whose handler fails and refunds its row (`server_shutdown`), waiting `STUDIO_CHAT_SHUTDOWN_GRACE_SECONDS`. The **sweep** is the only worker (`StudioChatSweepWorker`, `src/workers/studio_chat.py`, name `studio_chat_sweep`, leader-leased): every `STUDIO_CHAT_SWEEP_INTERVAL_SECONDS` it fails (`reply_timeout`) and refunds, one transaction per row, every artist message and draft `pending` for longer than the reply deadline + 30 s. Started only when chat is active and workers are on.
- **MCP OAuth sweep** (`McpOAuthSweepWorker`, `src/workers/mcp_oauth_sweep.py`; name `mcp_oauth_sweep`, leader-leased): every `MCP_SWEEP_INTERVAL_SECONDS` deletes, in batches of 500, tokens expired for over a day, grants revoked longer than `MCP_REVOKED_GRANT_RETENTION_DAYS` and clients never authorized after `MCP_UNUSED_CLIENT_TTL_HOURS`. Started only when workers run and `MCP_ENABLED`.
- **Push dispatcher** (`src/workers/push_dispatcher.py`): fans out real-time events as Web Push notifications. Deliberately does **not** subclass `PeriodicWorker` — it's a long-lived Redis Pub/Sub read loop (`psubscribe("user:*")` + `subscribe("system:broadcast")`), not a tick — but reuses the same `LeaderLease` so only one process holds the subscription in multi-worker deployments. Starts only when `Settings.push_enabled` (VAPID keys + `REDIS_URL` all set). See §15b of `docs/BACKEND_API_REFERENCE.md` for the event → notification mapping and wire contract.
- **Content retention sweeper** (`ContentRetentionWorker`, `src/workers/content_retention.py` + `ContentRetentionService`, `src/api/services/content_retention.py`): enforces `expires_at` on `generation_outputs`/`user_images` — deletes expired DB rows first (bulk core `DELETE`, batched via `Settings.content_cleanup_batch_size`/`content_cleanup_max_batches_per_run`), soft-deletes jobs left with zero outputs, purges the matching `library_asset_metadata`/`library_asset_tags` rows (polymorphic, no FK — orphaned otherwise), commits, then best-effort deletes the matching R2 objects (`R2StorageService.delete_many`). **It skips held assets** (S1-P3): `get_expired` returns only rows with `NOT EXISTS (library_asset_holds)` and takes them `FOR UPDATE SKIP LOCKED`; a hold that commits in the one window those cannot close makes the batch `DELETE` fail on `fk_library_asset_holds_*` — the batch is rolled back, `content_retention.hold_conflict` is logged (counts only), the table's loop stops and the next tick retries; no R2 object of an undeleted row is ever deleted. Deliberately opts out of the leader lease (`use_leader_lease=False`, D5) — sweep deletes are idempotent (a row already gone isn't reselected; an R2 delete of a missing key is a no-op), so duplicate ticks across instances are harmless; revisit if Apex goes multi-replica and duplicate R2 delete traffic becomes worth avoiding. Starts only when `Settings.content_cleanup_enabled` and R2 is configured. ⚠️ With the default `RETENTION_DAYS=7`, all user generations are deleted a week after creation — confirm the production retention value before enabling in prod.
- **Media ingest and PDQ ledger** (`src/api/services/media_ingest/`, `src/api/services/media_hash_ledger.py`, `media_hashes`): every new **image or video** original is prepared before R2 by the process-local shared ingestor; **audio has no perceptual hash** (uploads only: `prepare_audio` uses stream copy for MP3 frames, M4A and WAV, lossless re-encode for FLAC with bit-identical samples, strips metadata and computes waveform peaks; no ledger row, `MediaHashMediaType` is unchanged). It strips unapproved container metadata, bakes static orientation, and hashes the exact stored image/video samples under immutable profiles. ICC/colour/aspect and compressed rendering data are functional exceptions, so “sanitized” does not mean every identifying byte is removed. Original row → ledger rows → mandatory flush must occur before each optional thumbnail savepoint. Ledger rows survive content retention/deletion, cascade with a hard user deletion, and null their job relation on hard job deletion. See `docs/designs/media-ingest-pdq-ledger.md` for format, animation, failure, and transaction details.

---

## Bundle System (Aisha)

Bundles are versioned, reproducible ComfyUI environment configurations:

```
config/bundles/{bundle_name}/{version}/
├── bundle.yaml          # Metadata, ComfyUI commit, custom nodes, models
├── requirements.lock    # Frozen pip dependencies
├── workflow.json        # ComfyUI workflow (GUI or API format)
└── extra_model_paths.yaml  # Optional model path overrides
```

- **Version format**: `YYMMDD-nn` (e.g., `260101-01`)
- **Current symlink**: `config/bundles/{name}/current -> {version}/`
- **Deploy modes**: full, models-only, dry-run

---

## Environment Variables

Critical env vars (see `.env.example` for full list):

```bash
# Database
DATABASE_URL=postgresql+asyncpg://apex:apex@localhost:5432/apex

# Cloudflare R2
R2_ACCOUNT_ID=...
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
R2_BUCKET_NAME=apex-user-content
CONTENT_URL_TTL=10800           # Cache-Control max-age for content proxy (seconds, default 3h)
AUDIO_UPLOAD_MAX_MB=80          # Max audio upload size (1-94; router adds 1 MiB multipart slack); images and videos keep MAX_UPLOAD_SIZE_MB (20)
IMAGE_MAX_INPUT_MEGAPIXELS=100.0  # Decompression-bomb gate: max decoded pixel count (MP) for input images (upload + i2i remix), enforced before full decode

# Content retention sweeper (enforces RETENTION_DAYS)
CONTENT_CLEANUP_ENABLED=true             # Enable the periodic content retention sweeper
CONTENT_CLEANUP_INTERVAL_SECONDS=900     # Seconds between sweep runs (60-86400)
CONTENT_CLEANUP_BATCH_SIZE=500           # Max expired rows fetched per batch, per content type (1-5000)
CONTENT_CLEANUP_MAX_BATCHES_PER_RUN=20   # Upper bound on batches drained per run — backlog control (1-200)

# Health snapshot persistence (Phase 4)
HEALTH_SNAPSHOT_INTERVAL_SECONDS=60   # Snapshot cycle interval (10–600s, default 60)
HEALTH_SNAPSHOT_RETENTION_DAYS=30     # Retention period for health_snapshots table

# Web Push (all three + REDIS_URL required to enable — see Settings.push_enabled)
VAPID_PUBLIC_KEY=...           # Generate with: uv run python tools/generate_vapid_keys.py
VAPID_PRIVATE_KEY=...          # Never commit — secrets/env only
VAPID_SUBJECT=mailto:ops@apex.ai
PUSH_BROADCAST_CONCURRENCY=10  # Max concurrent Web Push sends per broadcast fan-out batch

# Legal documents (see docs/CONFIGURATION.md)
LEGAL_DOCUMENTS_DIR=legal      # manifest.toml + {product}/{doc_type}/{YYYY-MM-DD}.md; validated at startup

# Media Project Studio (default off; routes answer 404 when off — see docs/CONFIGURATION.md)
STUDIO_ENABLED=false

# MCP server and its OAuth server (default off; every MCP / OAuth path answers 404 when off — see docs/CONFIGURATION.md)
MCP_ENABLED=false               # when on: API_PUBLIC_URL_VEX + API_PUBLIC_URL_SYNTHARA (bare https origins) and REDIS_URL
MCP_CONSENT_FRONTEND_PATH=/connect/authorize  # + MCP_*_TTL_*, MCP_SWEEP_INTERVAL_SECONDS, MCP_ALLOWED_ORIGINS, RATE_LIMIT_MCP_*

# Shared LLM registry (src/llm; keys are read only when a feature that calls a model is on — see docs/CONFIGURATION.md)
LLM_DEFAULT_MODEL=grok
LLM_MODELS={"grok":{"base_url":"https://api.x.ai/v1","api_key_env":"XAI_API_KEY","model":"<xai-model-id>"},"qwen":{...}}   # api_key_env is the NAME of an env var

# Studio planner runs — LLM spend, separate kill switch (briefs go to the configured provider; see docs/CONFIGURATION.md)
STUDIO_RUNS_ENABLED=false
STUDIO_LLM_MODEL_BY_KIND={"plan":"qwen"}   # run kind -> LLM_MODELS key (set per deployment; blank = {}); a kind without an entry uses LLM_DEFAULT_MODEL
STUDIO_RUN_PRICES={"plan":1,"lyrics":1,"revise_lyrics":1}

# Studio artist chat — LLM spend, its own kill switch (chat text goes to the configured provider + our Redis; see docs/CONFIGURATION.md)
STUDIO_CHAT_ENABLED=false
STUDIO_CHAT_MODEL=grok              # (compose default; qwen to switch) an LLM_MODELS key whose entry has "supports_streaming": true (default LLM_DEFAULT_MODEL)
STUDIO_CHAT_MESSAGE_PRICE=1         # + STUDIO_MEMORY_DRAFT_PRICE, STUDIO_CHAT_MAX_OUTPUT_TOKENS, ..._REPLY_DEADLINE_SECONDS, ..._MAX_PENDING_PER_USER, ..._JOBS_PER_USER_PER_HOUR

# Suno link (a user's own suno.com account; needs STUDIO_ENABLED + REDIS_URL; see docs/CONFIGURATION.md)
SUNO_LINK_ENABLED=false
SUNO_CLIENT_ID=...  SUNO_CLIENT_SECRET=...  SUNO_REDIRECT_URI=https://<host>/v1/integrations/suno/callback
SUNO_MCP_URL=https://api.suno.com/mcp
SUNO_DOWNLOAD_HOST_SUFFIXES=...   # required when on
EXTERNAL_TOKEN_KEYS={"k1":"<base64 of 32 random bytes>"}  EXTERNAL_TOKEN_ACTIVE_KEY=k1
SUNO_IMPORTS_PER_USER_PER_HOUR=30  # + SUNO_DOWNLOAD_FORMAT, SUNO_HTTP_TIMEOUT_SECONDS, SUNO_SCOPES, ...

# Suno generation (songs on the user's own Suno credits; needs the Suno link; see docs/CONFIGURATION.md)
SUNO_GENERATION_ENABLED=false   # when on, SUNO_DOWNLOAD_HOST_SUFFIXES must cover suno-data-uploads.s3.amazonaws.com
SUNO_GENERATIONS_PER_USER_PER_HOUR=20  # + SUNO_GENERATIONS_ACTIVE_PER_USER, SUNO_GENERATE_SCOPES, SUNO_GENERATION_*

# Studio shot takes (video takes of storyboard shots; need STUDIO_ENABLED and the Wan provider below; see docs/CONFIGURATION.md)
STUDIO_TAKES_IN_FLIGHT_PER_USER=3  # + STUDIO_TAKES_QUEUED_PER_USER, STUDIO_TAKES_PER_SHOT, STUDIO_TAKE_SUBMIT_*, STUDIO_TAKE_WORKER_IN_PROCESS, STUDIO_TAKE_QUEUE_DEADLINE_SECONDS, STUDIO_TAKE_LEASE_SECONDS

# Alibaba Model Studio / Wan (empty URL or key = provider disabled; see docs/CONFIGURATION.md)
MODEL_STUDIO_BASE_URL=https://<workspace>.ap-southeast-1.maas.aliyuncs.com   # https origin, no path
MODEL_STUDIO_API_KEY=...       # sk- key; SecretStr, never logged
WAN_VIDEO_POLL_INTERVAL=15     # + WAN_VIDEO_MAX_POLL_TIME, WAN_VIDEO_FINALIZATION_LEASE_SECONDS, WAN_VIDEO_WORKER_IN_PROCESS, ...

# Aisha-specific
ACS_COMFYUI_PATH=/workspace/ComfyUI
ACS_BUNDLES_PATH=config/bundles
ACS_HF_TOKEN=...            # HuggingFace (private models)
ACS_CIVITAI_API_TOKEN=...   # Civitai model downloads
```

### NowPayments dashboard requirements

Per-product dashboard config that has no code-side representation — must be set manually:

- **IPN format: any of them.** `NowPaymentsGateway.verify_webhook` HMAC-verifies against the raw wire bytes first, then against a lexeme-preserving canonical re-serialization (`src/api/services/payments/ipn_canonical.py`) that reproduces NowPayments' signed bytes regardless of whether numbers arrive as JSON literals ("Classic"), quoted strings ("All-Strings"), or mixed. The dashboard toggle is no longer a correctness dependency — historically this implementation required "All-Strings"; that constraint is gone.
- **IPN callback URL is no longer a dashboard responsibility.** Apex sends an explicit per-invoice `ipn_callback_url` (`Settings.nowpayments_ipn_callback_url`, e.g. `https://api.example.com/v1/billing/webhooks/nowpayments`) on every invoice-creation call, which NowPayments prefers over the store-level dashboard URL. This is required config — invoice creation raises (500) if it's unset — because staging and prod share one NowPayments account and a single dashboard field can't route both. Keep the IPN *secret* configured per-product as before (unrelated to the callback URL). The dashboard's "resend IPN" button remains the recovery tool for missed deliveries and is safe against our idempotent handler.
- **Payout currency + payout wallet address** configured per product — settlement conversion from whatever currency the customer paid in happens on the NowPayments side, not in Apex.
- **Enabled-currencies list** — Apex never validates `pay_currency` against a hardcoded list; NowPayments' own 4xx on invoice creation is the validator.

---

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
- No `f"..."` in log calls — use `logger.info("message %s", var)` format (lazy evaluation)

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

## Testing

```bash
# Run all tests
pytest -v

# Run with coverage
pytest --cov=src --cov-report=term-missing

# Run specific test file
pytest tests/test_schemas.py -v
```

- **Fixtures**: Use `tmp_path` for filesystem tests, factory fixtures for models
- **Async tests**: `pytest-asyncio` with `asyncio_mode = "auto"` (no `@pytest.mark.asyncio` needed)
- **Mocking R2**: Use `moto[s3]` for S3-compatible storage mocks
- **Schema validation**: Test via `msgspec.json.decode()` to exercise constraint validation
- **An assertion never has the same expression on both sides** (`assert f(x) == f(x)`, `assert Value(1) == Value(1)`): it passes for any `f` and tests `dataclass`, not our code. For determinism, bind two calls to two names (`first = f(x)`, `second = f(x)`, `assert first == second`); for value equality, build the sides differently and add the negative case. `rg -n --pcre2 "assert (.+) == \1\s*$" tests` must find nothing.
- **A concurrency test proves a specific session is blocked, then never leaves it behind.** The racing request reports its backend pid first (`tests.db_locks.backend_pid`, same session as its work) and the test waits on exactly that backend (`wait_until_blocked(engine, pid)`; `wait_until_blocked_by(engine, holder_pid)` when only the lock holder is known) - never on "some session has `wait_event_type = 'Lock'`". The probe runs in `AUTOCOMMIT`: `pg_stat_activity` is cached for the length of a transaction, so polling inside one transaction never sees a backend that starts waiting later. Every racing task is awaited (`asyncio.gather(task, return_exceptions=True)` in a `finally`) **after** the session block that holds the lock has exited, so a failure is one clean `FAILED` and the fixture teardown never meets a live transaction.
- **Layout tests check tracked source, not directories**: a stale `__pycache__` left by another checkout makes a directory "exist". Assert on `rglob("*.py")`, never on `.exists()` of a package that was removed.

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
