# OAuth server

Scope: the public-client OAuth 2.1 server used by MCP in `src/oauth_server/`; contract `docs/contracts/mcp-connect-contract.md`.

## Invariants

- **Import rule:** `src/oauth_server` imports only the standard library, `msgspec`, `structlog` and itself (architecture test). The host reaches it through `ports.py`; its *tenant* is a product id and its *subject* a user id. It never commits.
- **Storage:** clients, grants and token digests in PostgreSQL; pending authorizations (10 min) and codes (60 s) in the operational Redis pool, single use by `GETDEL`. Tokens, codes, verifiers and `state` are never stored or logged in the clear; client ids are logged as their first 8 characters.
- **A token lives only as long as its grant:** revoking a grant ends everything it issued. A refresh is one conditional `UPDATE`; presenting a spent refresh token revokes the grant (so does the loser of two concurrent refreshes), and the `RefreshReused` that reports it must be **committed**.
- **OAuth endpoints answer RFC bodies**, never `ErrorEnvelope`; nothing is sent to a redirect URI before the client and the URI are both validated. The consent page's `verified` comes from the redirect URIs (`known_clients.py`), never the client's name. `http_exception_handler` forwards `exc.headers`: the `WWW-Authenticate` challenge depends on it.

## Gotchas

- Authorization codes are single-use and short-lived.

## Tests that guard this

- `tests/unit/oauth_server/test_architecture.py`
- `tests/unit/oauth_server/test_registration.py`
