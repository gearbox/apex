# Integrations

Scope: third-party API adapters in `src/integrations/`.

## Invariants

19. **`src/integrations/` is the home of third-party APIs and imports no app layer** — each package is an adapter to one outside service: it imports only the standard library, `httpx`, `msgspec`, `structlog`, `cryptography` and `src.core`, **never** `src.studio`, `src.api`, `src.db` or `src.workers`, and the studio never imports it (architecture tests: `tests/unit/test_integrations_architecture.py`, `tests/unit/studio/test_architecture.py`). It returns its own value types (never wire Structs), keeps user text out of `repr`s and errors, and the application code joining it to Apex lives in `src/api/services` (wiring in a dependency module of its own, e.g. `src/api/dependencies/suno.py`). What both sides must share (tokens, the refusal errors, the client-facing error base) lives in `src/core/external_providers.py`.

## Gotchas

- Provider-specific behavior belongs in adapters, not business logic.

## Tests that guard this

- `tests/unit/test_integrations_architecture.py`
