# Legal documents

Scope: legal documents, acceptance, and enforcement in `legal/` and `src/api/services/legal/`; contract `docs/contracts/legal-documents-contract.md`.

## Invariants

14. **Legal documents & acceptance** — versioned markdown in `legal/{product}/{doc_type}/{YYYY-MM-DD}.md`, declared in `legal/manifest.toml` (strict bijection, strictly increasing versions, first version must set `requires_reacceptance`, and every entry pins the normalized-content SHA-256). **Published versions are immutable:** change text by publishing a new dated file, never editing an accepted version in place. Version = effective date (UTC); "current" = latest `version <= today`; "required" = latest effective version with `requires_reacceptance`. `LegalDocumentRegistry` is built once in `init_services` (a hash mismatch, an unsatisfiable `ProductConfig.required_legal_documents`, or — in production — a `DRAFTING NOTE`/unresolved bracket placeholder fails startup) and exposed on `app.state["legal_registry"]`. Acceptances are append-only rows in `legal_acceptances` (version + `content_sha256` + IP + UA + source); sensitive-data consent withdrawal is recorded only by `DELETE /v1/users/me`.
    - **`legal/synthara` files are templates.** The only brackets allowed are the operator fields that `apex-secrets/tools/publish_legal.py` fills in. Production mounts the published copies (`LEGAL_DOCUMENTS_DIR`); never write the operator's identity in this public repository. A new version must be published there before it is deployed (`src/cli/preflight.py` checks). A document states facts: when a change adds a recipient, a kind of data or a retention period, publish a new version in the same PR.
    - **Enforcement lives in `auth_guard`**: access tokens carry an `lgl` claim (`required_digest` the user had satisfied at mint time, computed in `AuthService._create_token_pair` for register/login/refresh). On every non-safe method (anything but GET/HEAD/OPTIONS) the guard compares it to the registry's current digest — no DB hit — and raises `428 legal_acceptance_required` on mismatch. **New mutating routes are enforced by default.** Opt out only with `opt={"legal_exempt": True}` (`LEGAL_EXEMPT_OPT`), and add the route to the pinned set in `tests/unit/security/test_legal_guard.py`. `content_auth_guard` is not enforced.
    - **Ledger write rule:** every `legal_acceptances` write first takes the per-user advisory lock (`LegalAcceptanceRepository.lock_user_ledger`). Event order is `seq` (`BIGINT GENERATED ALWAYS AS IDENTITY`, drawn at INSERT under that lock), **never timestamps** — `created_at` is `clock_timestamp` insertion-time evidence only. `record_acceptances` re-reads `users.is_active` (plain column `SELECT`, no row lock) *after* the lock and raises `LegalAccountInactiveError` (401 `account_inactive`), so an acceptance can't land after a concurrent closure's `WITHDRAW`.
    - After `POST /v1/legal/acceptances` the client must `POST /v1/auth/refresh` to get a token with the new `lgl` (the legal controller never mints tokens). For signup and re-acceptance, fetch `/v1/legal/current` first and then each document with its exact `?version=` — never render the cacheable current alias and submit a separately fetched hash. Frontend contract: `docs/contracts/legal-documents-contract.md`.


## Gotchas

- Mutating routes are enforced by default; exemptions require the pinned legal guard test.

## Tests that guard this

- `tests/unit/test_legal_acceptance_service.py`
- `tests/unit/security/test_legal_guard.py`
