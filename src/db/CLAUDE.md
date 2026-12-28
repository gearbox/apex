# Database

Scope: database models, repositories, migrations, and conventions in `src/db/` and `alembic/`.

## Invariants

4. **SQLAlchemy 2.1 style** — `Mapped[]` type annotations, `mapped_column`, async sessions via `asyncpg`.
   - Multi-column statements are typed with the variadic form: `Select[FeedbackReport, str]`, not `Select[tuple[FeedbackReport, str]]`.
   - Result rows are unpacked directly (`for a, b in result.all()`, `dict(result.all())`) — never `.tuples()`, which is deprecated in 2.1. Repositories still annotate returns as `tuple[...]` / `Sequence[tuple[...]]`; don't retype them to `Row[...]`.
   - PostgreSQL `DISTINCT ON` uses `.ext(distinct_on(col))` from `sqlalchemy.dialects.postgresql`; `Select.distinct(col)` with an expression is deprecated. (`func.distinct(...)` inside an aggregate is the plain SQL `DISTINCT` and is unaffected.)
   - `SADeprecationWarning` is an error under pytest (`filterwarnings` in `pyproject.toml`), so a deprecated call on any exercised path fails the suite.

5. **Repository pattern** — `BaseRepository` provides shared `get`-with-optional-owner and cursor pagination helpers. Domain repositories (`JobRepository`, `OutputRepository`, `UserImageRepository`, `UserRepository`, `BillingRepository`, `LibraryRepository`, `LibraryProjectRepository`, `LibraryTagRepository`) wrap all DB queries. Injected with `AsyncSession`. All query methods must accept and filter by `product_id` where applicable.

12. **Cursor-only pagination** — all paginated endpoints use keyset (cursor) pagination via `CursorPage[T]` with the `limit+1` fetch pattern. **Never use `OFFSET`-based pagination.** Cursor pagination is stable under concurrent inserts, avoids O(offset) scans, and is the project standard established in `docs/designs/pagination-unification-design.md`.
    - Repository `list_*` methods accept `cursor_ts: datetime | None` and `cursor_id: UUID | None` — not `offset`.
    - `BaseRepository._list_by_user_cursor` provides the shared implementation.
    - Cursor encoding/decoding lives in `src/api/schemas/pagination.py` (`encode_cursor` / `decode_cursor`).
    - The `has_more` flag is derived from `len(results) > limit` — no `COUNT(*)` queries for pagination.

## Database Conventions

- **Async migrations** — `alembic/env.py` uses `async_engine_from_config` + `asyncio.run`
- **UUIDs as primary keys** — `PG_UUID(as_uuid=True)` everywhere
- **Timestamps** — `DateTime(timezone=True)` with `server_default=text("CURRENT_TIMESTAMP")`
- **Composite indexes** — defined in `__table_args__` tuples
- **Soft patterns**: `FOR UPDATE SKIP LOCKED` for job queue assignment (prevents race conditions)

### Models

| Model | Table | Purpose |
|-------|-------|---------|
| `User` | `users` | User accounts with auth, admin flag; `preferred_billing_account` stores personal/enterprise preference |
| `RefreshToken` | `refresh_tokens` | JWT refresh token rotation |
| `GenerationJob` | `generation_jobs` | Job queue: status tracking, prompts, analytics; `source_job_id`, `source_output_id`, `input_image_id` for lineage; `hidden_from_library`: a generic flag, the library listing, lineage, descendants and counts leave the outputs of such a job out and never learn why |
| `UserImage` | `user_images` | Uploaded input images metadata; `origin` `upload` \| `studio_final_cut` (a literal `CHECK`) |
| `GenerationOutput` | `generation_outputs` | Generated output images metadata |
| `TokenAccount` | `token_accounts` | Token balance accounts (personal or enterprise) |
| `TokenTransaction` | `token_transactions` | Append-only token ledger (debits, credits, refunds). A trigger refuses every update and delete, except a closed user's own rows during `AccountErasureRepository.erase` |
| `SignupBonusSettings` | `signup_bonus_settings` | One row per product: `tokens` (0 = off), `daily_limit`; edited by admins; locked while a bonus is decided |
| `SignupBonus` | `signup_bonuses` | A bonus earned by verifying an email: `granted` or `held`; unique per user and per `(product_id, inbox_key)`; `CASCADE` from `users` |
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
| `McpOAuthClient` | `mcp_oauth_clients` | A dynamically registered public OAuth client (MCP), per product; `client_id` unique; 1–5 `redirect_uris`; `last_authorized_at` NULL = never used, swept |
| `McpOAuthGrant` | `mcp_oauth_grants` | One user's approval of one client ("a connected app"); partial unique one live grant per `(user_id, client_pk)`; `refresh_expires_at` moves with each rotation; `revoked_at` + `revoked_reason`; `ON DELETE CASCADE` from `users` and the client |
| `McpOAuthToken` | `mcp_oauth_tokens` | The **digest** of an access or refresh token; `rotated_at` marks a spent refresh token; no revoked flag (the grant's decides); `ON DELETE CASCADE` from the grant |
| `StudioSunoGeneration` | `studio_suno_generations` | A Suno generation job: `queued → submitted → succeeded \| failed`, `queued → failed`, guarded `UPDATE`s bump `revision`; composite owner FK to the track (`CASCADE`); `payload` (the frozen request, user text), `UNIQUE (user_id, idempotency_key)`; plan / lyrics pins `ON DELETE SET NULL`; `error_code` set exactly when `failed`, `suno_code` Suno's machine code; `lease_until` / `next_attempt_at` / `attempts` drive the worker |
| `StudioSunoSong` | `studio_suno_songs` | A song a generation made: composite `(generation_id, track_id)` FK (`CASCADE`), `position`, `external_ref` (unique per owner), status `pending` / `streaming` / `complete` / `error`, title, duration, image and page URLs. No audio, no download URL, and no link to the audio version it was kept as (derived by join) |
| `ExternalAccountLink` | `external_account_links` | A user's connected third-party account (Suno link): `UNIQUE (user_id, product_id, provider)`, both tokens as AES-256-GCM ciphertext with the `key_id` that sealed them, `access_expires_at`, `status` (`active` / `reauth_required`), `scopes` as granted; `ON DELETE CASCADE` from `users`, and deleted explicitly on self-closure; no provider user id or name |
| `LegalAcceptance` | `legal_acceptances` | Append-only legal events: one row per ACCEPT/WITHDRAW of one document version (`content_sha256`, IP, UA, source); CHECK: ACCEPT requires a hash; `ON DELETE CASCADE` from `users` only |
| `StudioArtist` | `studio_artists` | Reusable artist persona; name unique case-insensitively per owner; `suno_voice_id` is the default voice of Suno generations (065, format CHECK only); `style_tags`/`global_avoid` are exportable, `persona`/`voice_notes`/`aesthetic_references` are planner-only and never exported |
| `StudioArtistMemory` | `studio_artist_memories` | An episode of an artist's fictional life: mutable; carries its own `user_id` / `product_id` like every studio table, and a composite FK `(artist_id, user_id, product_id) → studio_artists (id, user_id, product_id)` (`ON DELETE CASCADE`; the target is `uq_studio_artists_id_owner`) makes a memory whose owner differs from its artist's unrepresentable — every repository query filters the memory's own scope; `status` (`active` / `archived`) and `origin` (`user` / `chat`) are CHECKs from their enums; `themes` / `imagery` are varchar arrays (the service's length check is the only guard against silent truncation); never exported, never in a renderer projection |
| `StudioProjectProfile` | `studio_project_profiles` | 1:1 studio extension of `library_projects` (PK = `library_project_id`, `ON DELETE CASCADE`); release kind, artist (`NO ACTION` FK → 409 `artist_in_use`), concept |
| `StudioTrack` | `studio_tracks` | Ordered track (deferred unique `(project, position)`); per-kind version counters (never reused); `current_plan/lyrics_version_id` as composite same-track FKs; tracks → profile is `NO ACTION` |
| `StudioDocumentVersion` | `studio_document_versions` | Immutable plan/lyrics snapshot (JSONB, `schema_version`, `content_hash`); tree via composite `(parent, track, kind)` FK; lyrics carry `based_on_plan_version_id`; `UNIQUE NULLS NOT DISTINCT (track, kind, parent, hash)` makes create idempotent |
| `StudioRun` | `studio_runs` | Planner run (an LLM job; kinds `plan` / `lyrics` / `revise_lyrics` / `storyboard` / `shot_prompt`; a `shot_prompt` run writes `result_text`, never a version, and does not hold its track): `queued → running → succeeded \| failed`, `queued → cancelled`; terminal-once guarded `UPDATE`s bump `revision`; `UNIQUE (user_id, idempotency_key)`, partial unique `uq_studio_runs_one_active_per_track`; `request` / `context_snapshot` hold user text (never logged or returned); `inputs` (ids + language, resolved at submit; SQL `NULL` exactly for `plan`; no FK on purpose) is what the run works on; results point at versions `ON DELETE SET NULL`; cascades with the track |
| `LibraryAssetHold` | `library_asset_holds` | A pin on a library asset by an opaque holder: exactly one of `upload_id` / `output_id` (CHECK) as typed FKs **`ON DELETE NO ACTION`** (the database refuses to delete a held asset; a user hard-delete still cascades), `holder_kind` (namespaced, e.g. `studio.cast_reference`) + `holder_id`; partial uniques `(upload_id\|output_id, holder_kind, holder_id)` double as the `EXISTS (hold)` indexes; the library never imports the holder's context |
| `StudioCastMember` | `studio_cast_members` | A cast member: `name` unique per owner case-insensitively (`lower(name)`), `description`, `appearance` (≤ 320, a prompt fragment from ); `uq_studio_cast_members_id_owner` is the target of the composite owner FKs and of the artist's performer link |
| `StudioCastReference` | `studio_cast_references` | A labelled reference image: composite owner FK to the member (`CASCADE`), `label` unique per member (`lower(label)`), dense `position` (`UNIQUE … DEFERRABLE INITIALLY DEFERRED`), `hold_id NOT NULL UNIQUE` FK → `library_asset_holds` (`NO ACTION`): the asset is read through the hold |
| `StudioCastLook` | `studio_cast_looks` | A named subset of a member's references; `name` unique per member (`lower(name)`); may end up empty when its references are deleted |
| `LibraryAudioProfile` | `library_audio_profiles` | Probed facts (`codec`, `sample_rate_hz`, `channels`, `bit_rate`) and the 2,048-byte waveform peaks of one stored audio asset; library-owned, exactly one of `upload_id` / `output_id` (CHECK) as typed **`ON DELETE CASCADE`** FKs with a partial unique each; `duration_ms` is the asset row's own column.  `detail_peaks` (`bytea`, `STORAGE EXTERNAL`, one `int8` min/max per 20 ms, even and ≤ 90,100 B by CHECK) + `detail_peaks_version`, both NULL until computed (CHECK: together) |
| `LibraryAudioAnalysis` | `library_audio_analyses` | Normalized cached bpm, meter, key, beats, section spans, drop counts and partial status, keyed by typed library asset and source (`suno` / `apex`). The asset FKs cascade. `analyzer` (≤ 64) is set exactly for `apex` (a CHECK); `upsert` leaves an identical row (same content **and** analyzer) untouched and otherwise replaces it in place. |
| `AudioAnalysisJob` | `audio_analysis_jobs` | A request to analyze a library audio asset, and the queue row an analyzer claims (`FOR UPDATE SKIP LOCKED`): `queued → running → succeeded \| failed`, terminal-once guarded `UPDATE`s on `lease_token`; exactly one of `upload_id` / `output_id` (typed `CASCADE` FKs, so the asset takes its job with it), `kind` (`musical`), partial unique `uq_audio_analysis_jobs_active_upload` / `_output` (one queued or running job per asset and kind); `audio_version_id` and `analysis_id` are provenance (`ON DELETE SET NULL`); CHECKs tie `failed` ⇔ `error_code` and `running` ⇔ `lease_token`; holds no user text |
| `StudioShotTake` | `studio_shot_takes` | One video take of a storyboard shot: owned by `(audio_version_id, shot_id)` (composite owner FK, `CASCADE`), `fingerprint` of what the shot showed, `status` `queued → submitted \| failed` (everything after `submitted` is the job's own status, read through the join), `job_id` `ON DELETE SET NULL` (a take whose job went away reads `expired`), the exact `prompt` + `prompt_source`, `mode` `r2v \| t2v`, `reference_ids` in prompt order, `attempts` (the claim generation), `next_attempt_at` / `lease_expires_at` for the submitter; user text: never logged |
| `StudioFinalCut` | `studio_final_cuts` | One music video of a storyboard's picked takes: composite owner FK to the audio version (`CASCADE`), `storyboard_id` `ON DELETE SET NULL`, the frozen `plan` + `plan_hash`, `status` `queued → running → completed \| failed`, `lease_token` / `lease_expires_at` / `attempts` for the assembler, `hold_id` → the library hold on `video_upload_id` (`NO ACTION`) |
| `StudioFinalCutRequest` | `studio_final_cut_requests` | Request idempotency record `(user_id, idempotency_key) → (request_hash, final_cut_id)`, including de-duplicated requests; the cut FK is `ON DELETE CASCADE`, so deleting a cut forgets its keys |
| `StudioShotPick` | `studio_shot_picks` | The take chosen for a shot: `UNIQUE (audio_version_id, shot_id)`, composite `NO ACTION` FK to the take (a picked take cannot be deleted), `hold_id` → the library hold on the take's file (`holder_kind = studio.shot_pick`, released by every path that removes a pick) |
| `StudioStoryboard` | `studio_storyboards` | Immutable version per audio, with same-audio parent and timeline keys, `user` / `director` origin, content hash and coverage. `StudioTrackAudio` gains `next_storyboard_number` and `current_storyboard_id`. `StudioRun` gains `result_storyboard_id` with `ON DELETE SET NULL`. |
| `StudioAudioTimeline` | `studio_audio_timelines` | An immutable realized timeline of an audio version: composite owner FK to the track (`CASCADE`), `(audio_version_id, track_id)` → `studio_track_audio` (`CASCADE`), `(parent_id, audio_version_id)` self-FK (`NO ACTION`), `version_number` from the audio's counter (unique per audio), `origin` CHECK (`user` / `aligner`), `content` JSONB + `schema_version` + `content_hash`, `is_complete`; `UNIQUE NULLS NOT DISTINCT (audio_version_id, parent_id, content_hash)`; `studio_track_audio` gains `next_timeline_number` and the composite `current_timeline_id` pointer |
| `StudioTrackAudio` | `studio_track_audio` | A numbered audio version of a track: composite owner FK to the track (`CASCADE`), `hold_id NOT NULL UNIQUE` → `library_asset_holds` (`NO ACTION`; the asset is read through the hold, there is no `asset_ref`), `origin` CHECK (`upload` / `suno`; `external_provider` + `external_ref` set exactly for `suno` by `ck_studio_track_audio_external`, partial index `ix_studio_track_audio_external` for reusing a song's file), optional composite `(plan_version_id, track_id)` / `(lyrics_version_id, track_id)` links to `studio_document_versions` (`NO ACTION`), `duration_ms` snapshot; `analysis_source` (`suno` \| `apex`, `NULL` = automatic; a CHECK) is the analysis consumers read; `UNIQUE (track_id, version_number)` and `(id, track_id)` (the target of `studio_tracks.current_audio_version_id`) |
| `StudioCastLookReference` | `studio_cast_look_references` | Join `(look_id, reference_id)` + `cast_member_id`; both FKs are composite (`(look_id, cast_member_id)` → `studio_cast_looks`, `(reference_id, cast_member_id)` → `studio_cast_references`, `ON DELETE CASCADE`), so a look can only link its own member's references — the service check yields the `422`, the FKs are the backstop |
| `StudioArtistChat` | `studio_artist_chats` | A conversation with an artist: carries its own `user_id` / `product_id`, tied to its artist by the composite owner FK `(artist_id, user_id, product_id)` (`ON DELETE CASCADE`); `message_count` (CHECK ≤ 200) and `next_position` are counters under the chat lock; `updated_at` = last message (a rename leaves it) |
| `StudioArtistChatMessage` | `studio_artist_chat_messages` | A chat message; owner FK to the chat; `UNIQUE (chat_id, position)`, `UNIQUE (chat_id, client_message_id)`; **partial unique `uq_studio_chat_one_pending_reply`** (one `pending` artist message per chat); a user message is born `complete`; an artist message `pending → complete \| failed`, terminal once (guarded `UPDATE`, `revision`); CHECKs tie role/status/price/error/finished; holds chat text — never logged |
| `StudioMemoryDraft` | `studio_memory_drafts` | An LLM job turning one message into a memory draft (the chat's own table, **not** a `studio_runs` kind); owner FKs to the message and the chat; `UNIQUE (user_id, idempotency_key)`, partial unique one `pending` per source; `draft` JSONB (`none_as_null`) set exactly when `complete` |
| `StudioUsage` | `studio_usage` | Append-only ledger of accepted, hourly-limited studio jobs: priced LLM jobs and Suno song/cover imports: `user_id` (the only FK, `ON DELETE CASCADE`), `product_id`, `kind` (`chat_message` / `memory_draft` / `run` / `suno_import` / `suno_generation` / `suno_cover_import`, CHECK from `StudioUsageKind`), `created_at`; song and cover imports share `SUNO_IMPORTS_PER_USER_PER_HOUR`; index `ix_studio_usage_window (user_id, product_id, kind, created_at)`; the hourly limits count it (a delete of a chat, track or run cannot reset them); purged per user, under the quota lock, past one hour; holds no text |

---


## Locks

- Queue claims use `FOR UPDATE SKIP LOCKED`; follow the aggregate lock order in the owning service doc.

## Gotchas

- Pagination is keyset-only; do not introduce `OFFSET`.

## Tests that guard this

- `tests/unit/test_db_integrity.py`
- `tests/unit/test_db_metadata.py`
