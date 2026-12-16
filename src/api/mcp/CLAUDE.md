# MCP host

Scope: MCP transport, tools, host wiring, and OAuth lifecycle workers in `src/api/mcp/`; contract `docs/contracts/mcp-connect-contract.md`.

## Invariants

20. **MCP and the OAuth server** (`src/oauth_server`, `src/api/mcp`, `src/api/services/mcp`, `src/api/routes/mcp_{oauth,connect}.py`,; contract `docs/contracts/mcp-connect-contract.md`). An MCP client connects to `{API origin}/mcp` and signs in through our own OAuth 2.1 server; one read-only tool today, `get_account`. Invariants:
    - **Invisible when off:** served only when `MCP_ENABLED`, the product has the `mcp` feature (`vex` and `synthara` do) and `API_PUBLIC_URL_{PRODUCT}` is set; an MCP or OAuth path on any other `Host` is **404** (`mcp_feature_guard`; `ProductMiddleware` answers the same for a host of no product). A bad configuration fails startup (`validate_mcp_config`).
    - **URL rule:** issuer = `API_PUBLIC_URL_{P}`, resource = `{issuer}/mcp`, consent page = `APP_URL_{P}` + `MCP_CONSENT_FRONTEND_PATH`; built once in `McpEndpoints`, **never from a request header**.
    - **One protocol version:** only `2026-07-28` is targeted: no session store, no version filter. An unauthenticated probe naming an older `MCP-Protocol-Version` still gets the 401 challenge.
    - **Ending sessions ends connections:** `SessionTerminationService.terminate_all` revokes every grant; `create_grant` locks the user row `FOR SHARE` and refuses a code approved at or before the revocation epoch.
    - **Adding an MCP tool:** put its handler in `src/api/mcp/tools/` and decorate it with `mcp_read_tool`; add its read method to `StudioCatalogService` and keep SQL in owner-scoped repositories.
    - Update `docs/contracts/mcp-tools-contract.md` with the arguments, output and error semantics.
    - Register Studio tools through `mcp_tool_handlers(settings)`; `get_account` remains available when Studio is disabled.
    - Keep result schemas descriptive because the MCP client reads their `outputSchema`.
    - `tests/unit/mcp/test_tool_registry.py` (C15) must pass for the handler guards, metadata, and page DTOs.

- **MCP OAuth sweep** (`McpOAuthSweepWorker`, `src/workers/mcp_oauth_sweep.py`; name `mcp_oauth_sweep`, leader-leased): every `MCP_SWEEP_INTERVAL_SECONDS` deletes, in batches of 500, tokens expired for over a day, grants revoked longer than `MCP_REVOKED_GRANT_RETENTION_DAYS` and clients never authorized after `MCP_UNUSED_CLIENT_TTL_HOURS`. Started only when workers run and `MCP_ENABLED`.

## Gotchas

- MCP and OAuth routes must stay invisible when disabled or when the host is not configured.

## Tests that guard this

- `tests/unit/mcp/test_settings_and_wiring.py`
- `tests/unit/mcp/test_tool_registry.py`
