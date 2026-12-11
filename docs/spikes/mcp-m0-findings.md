# M0 Synthara MCP spike findings

Status: **incomplete — no go/no-go verdict yet**. Local results below are not staging evidence. The locked design is Synthara MCP decisions v4, supplied locally as `agent_prompts/synthara-mcp-decisions.md` (excluded from this checkout's Git history). D3″ redirect rules have been checked locally: HTTPS, HTTP on `localhost` or `127.0.0.1`, and private-use schemes containing a dot are accepted; only the loopback port is ignored when matching. Fragment-bearing URIs are rejected and client names are capped at 128 characters.

| Criterion | Status | Evidence still required |
| --- | --- | --- |
| G1 claude.ai web and mobile | Pending | Registration, OAuth and tool calls from both surfaces on staging |
| G2 Claude Code | Pending | Loopback sign-in and tool call on staging |
| G3 Inspector | Pending | Proxy mode tool call and direct-mode CORS result |
| G4 refresh | Pending | Both clients after expiry, including the next rotated-token refresh |
| G5 two workers | Pending | 20 calls per client with `ASGI_WORKERS=2` and no session errors |
| G6 library fit | Partial | Local checks below; staging Redis and the client-observed schema still need confirmation |

## Evidence

| ID | Fact | Evidence |
| --- | --- | --- |
| E-M0-1 | `litestar-mcp==0.22.3` is the only new lockfile package. No existing packages were bumped. Its dependencies (anyio, httpx2, litestar, pyyaml and typing-extensions) were already in the lockfile. | `git diff uv.lock` |
| E-M0-2 | Local requests return the requested protected-resource metadata and a 401 Bearer challenge; direct HTTP access to the tool returns 403. The application exception handler discards exception headers, so `SpikeRecorder` appends the challenge to the `/mcp` 401 ASGI response. | `tests/unit/test_spike_mcp.py` |
| E-M0-3 | A local simulated client registered, approved, exchanged a PKCE code, rotated a refresh token, initialized MCP 2025-06-18, listed a read-only tool with an output schema, called it using a mocked database, and observed revocation. The session store and OAuth state used an in-memory Redis double. | `tests/unit/test_spike_mcp.py`; not a real-client or multi-worker result |
| E-M0-4 | Strict mypy, Ruff and formatter checks on the spike package pass locally. | `uv run mypy --strict src/spike_mcp`; `uv run ruff check src/spike_mcp`; `uv run ruff format --check src/spike_mcp` |
| E-M0-5 | D3″ redirect schemes, loopback matching, fragment rejection and the client-name cap have local coverage. | `tests/unit/test_spike_mcp.py` |

The following are **not observed yet**: client protocol versions; discovery paths and their order; session-header use and two-worker behavior; each client's full DCR metadata and authorize parameters; client origins, user agents and sources; refresh timing and rotation across actual client calls; revoke on disconnect; Inspector direct-mode CORS; client-received `tools/list`; Cloudflare behavior and rate limits. Populate the redacted client-step fixtures from actual staging logs before drawing a verdict. No client fixtures are fabricated here.

## Workarounds and M1 impacts

- The MCP response middleware adds `WWW-Authenticate` after Apex's exception handler renders the 401. Confirm the same header passes through Cloudflare unchanged.
- Origin allowlist starts empty. The local host-only resolution test uses a synthetic Origin; it does not establish what claude.ai sends.
- `/.well-known/openid-configuration` has an explicit 404 route so Litestar invokes the recorder even for that probe.
- Registration logging records known metadata fields and field names, rather than blindly logging arbitrary client-provided fields that could contain secrets. Inspect the captured clients' metadata for additional non-secret fields needed in fixtures.
- The spike matches the Host against the registry's Synthara domains directly, avoiding the registry's potentially cold public-suffix-list fetch during OAuth discovery.
- Session storage uses the operational Redis pool and an `mcp_spike:sessions` namespace; verify actual Redis and two workers on staging. This local test cannot prove either.
- M0 deliberately serves Synthara only and marks every client unverified, as the spike prompt directs. D2′ and D3″ require both products and verified labels for configured known clients in M1.
- D3″ requires a dot in private-use schemes but also gives `cursor://` as an example; that example has no dot. M0 follows the explicit dot requirement and rejects it. Resolve this discrepancy before M1 fixes the registration contract.
- M0 rejects reuse of a rotated refresh token with `invalid_grant`. D5 additionally calls for revoking the whole grant family on reuse in M1.

## Staging and cleanup

Run the client and tunnel checks in the spike prompt with the flag enabled and two workers, collect and redact actual observations, then fill in G1–G6. The checked-in staging Compose service enumerates environment variables, so use a staging-only Compose override or deployment UI to pass all six `MCP_SPIKE_*` settings and `ASGI_WORKERS=2` into the API container; placing them only in the Compose interpolation environment does not pass them through. After findings are accepted, disable the flag, restore the worker setting, remove `mcp_spike:*` Redis keys, and disconnect the test clients as directed in the prompt. None of those staging operations has been performed here.
