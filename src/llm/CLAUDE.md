# Shared LLM layer

Scope: shared structured and streaming chat-model ports in `src/llm/`; guarded-code invariants are checked by `tests/unit/studio/test_architecture.py` and `tests/unit/llm/test_llm_architecture.py`.

## Invariants

18. **Shared LLM layer (`src/llm`)** — every chat-model call goes through `src/llm`; nothing else talks to a model provider. The package imports only the standard library, `httpx`, `msgspec`, `structlog`, `pydantic` and `src.core`, and **never** `src.studio`, `src.api`, `src.db` or `src.workers` (architecture test: `tests/unit/llm/test_llm_architecture.py`); it names no consumer, no vendor and no model id. Consumers depend on `src.llm.port` (`StructuredLlmPort`, the streaming `ChatLlmPort` with `TextDelta` / `StreamEnd`, `LlmMessage`, the `Llm*` errors) and are handed a ready port; only wiring (`src/api/dependencies/common.py`) and the studio executor's constructor see `LlmModelRegistry` / `LlmClientFactory`.
    - **One registry, many consumers:** `LLM_MODELS` (key → entry; `api_key_env` is the NAME of an env var) and `LLM_DEFAULT_MODEL` are shared. A consumer that routes work to models keeps its **own** routing setting of registry keys (the studio's is `STUDIO_LLM_MODEL_BY_KIND`) and checks it with `validate_model_keys(setting, keys, entries)`; the registry has no per-consumer methods.
    - **Startup:** the *shape* of `LLM_MODELS` is validated whenever it is non-empty, whatever is enabled. API keys are read from the environment, and the registry and the one HTTP client are built, **only when `Settings.llm_required`** (a feature that calls a model is switched on; a new such feature joins that property), so a disabled feature never blocks boot on a missing key. A feature that is on needs a usable registry or startup fails naming the setting.
    - **Adapter rules:** request and response text is never logged and never put in an exception (log event `llm.call`: registry key, status, duration, token counts, attempt). **Streamed text never holds U+0000:** the adapter removes it from each chunk before it becomes a `TextDelta` and skips a chunk left empty (so only real text counts as delivered); structured replies are not touched — the studio walker refuses theirs. In `json_object` mode the schema instruction is part of the **leading** system message (a system message is never appended after the conversation); the caller's messages are never mutated. An unusable reply carries its token usage (numbers only) on the error.
    - **No assertions in guarded code:** no `assert` statement and no `raise AssertionError` in `src/llm/**`, `src/studio/planner/**`, `src/studio/services/run*.py`, `src/studio/services/run_kinds/**`, `src/studio/run_*.py`, `src/workers/studio_run.py`, and the artist chat (`src/studio/chat/**`, `src/studio/services/chat*.py`, `src/workers/studio_chat.py`) — those run under broad `except Exception` guards, where an assertion would be reported as an ordinary `internal_error` run failure (and vanishes under `python -O`). Make the invariant part of the type (tagged unions, required fields) or raise a named error (`PlannerStateError`). Enforced on the syntax tree in `tests/unit/studio/test_architecture.py`.

## Gotchas

- Guarded code restrictions are enforced by the architecture tests named below.

## Tests that guard this

- `tests/unit/llm/test_llm_architecture.py`
- `tests/unit/studio/test_architecture.py`
