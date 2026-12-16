# Generation validation

Scope: provider-neutral model validation and pricing in `src/api/services/generation/` and `src/core/`; contract `docs/contracts/wan-video-contract.md`.

## Invariants

16. **Registry-driven video validation & pricing** — `ModelMeta.video` (`VideoMeta`, `src/core/model_registry.py`) is the single source for video limits: `min_duration`/`max_duration`, `resolutions`, `supported_parameters` (`VideoParameter`: `audio`, `prompt_extend`), `input_anchored_modes`, `input_video` (`InputVideoConstraints`: accepted `formats`, `min_duration_ms`/`max_duration_ms`, `max_bytes`; `None` = the model takes no video source — non-`None` exactly when a mode accepts `MediaKind.VIDEO`), `max_combined_duration`, `bills_input_video_seconds`. Every field is required with **no default** — a new video model must decide each one. `GenerationService.generate` validates against it **before any billing call** (`src/api/services/generation/video_validation.py`: request phase, then resolved-source phase for V2V); never re-implement these rules in a provider's `validate`. An optional parameter sent non-`None` to a model that doesn't declare it raises `UnsupportedGenerationParameterError` (also for image models). `ModelMeta.seed_range` (`SeedRange`; `None` = unbounded, Wan is 0–2147483647) is enforced for **every** model by `validate_seed` (`generation/request_validation.py`) before any billing call; `null`/omitted always means random and `-1` is rejected, so there is one spelling of "random". Pricing: `quote = (token_cost + input_token_cost·k + per_second_token_cost·billed_seconds) · n`, with `billed_seconds = duration (+ input-video seconds when bills_input_video_seconds)`; `pricing_catalog.video_resolution` (NULL = any) selects the rule by four tiers (model+resolution → model → resolution → wildcard) and image jobs never match a resolution-specific rule. A per-second rule priced with `billed_seconds == 0` raises. Per-provider charge/refund rules come from `ProviderBillingPolicyRegistry.from_settings(settings)`.


## Gotchas

- Validate the source media kind and upload size before billing or ingest.

## Tests that guard this

- `tests/unit/test_generation_capabilities.py`
- `tests/unit/test_video_validation.py`
