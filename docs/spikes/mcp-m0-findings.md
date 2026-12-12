# M0 Synthara MCP spike findings

Status: **incomplete — no go/no-go verdict yet**. Local results below are not staging evidence. The locked design is Synthara MCP decisions v4, supplied locally as `agent_prompts/synthara-mcp-decisions.md` (excluded from this checkout's Git history). D3″ redirect rules have been checked locally: HTTPS, HTTP on `localhost` or `127.0.0.1`, and private-use schemes following RFC 3986 syntax and outside the denylist are accepted; only the loopback port is ignored when matching. Fragment-bearing URIs are rejected and client names are capped at 128 characters.

| Criterion | Status | Evidence still required |
| --- | --- | --- |
| G1 claude.ai web and mobile | Pending | Registration, OAuth and tool calls from both surfaces on staging |
| G2 Claude Code | Pending | Loopback sign-in and tool call on staging |
| G3 Inspector | Pending | Proxy mode tool call and direct-mode CORS result |
| G4 refresh | Pending | Both clients at about 11 minutes and again after 16 minutes, recording proactive versus after-401 refresh and token rotation |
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
- D3″ now accepts private-use schemes without a dot, including `cursor://`, subject to the scheme denylist.
- M0 rejects reuse of a rotated refresh token with `invalid_grant`. D5 additionally calls for revoking the whole grant family on reuse in M1.

## Staging and cleanup

Deploy using `docker-compose.mcp-spike.override.yml` with the staging Compose file, or put the same keys into the Portainer stack environment editor. Begin with `MCP_SPIKE_ALLOWED_ORIGINS` empty. If a `/mcp` 403 log reports `origin=https://claude.ai`, add that exact origin, redeploy without rebuilding, and record the change as evidence.

Before any client connects, run `curl -i <issuer>/.well-known/oauth-authorization-server`. It must return 200 JSON, and its `mcp_spike.request` event must show the public host. If cloudflared rewrites `Host` (for example to `api:8100`), product resolution returns 404 and `allowed_hosts` returns 403; fix the tunnel's `httpHostHeader` first.

Run the client and tunnel checks in the spike prompt with two workers, collect and redact actual observations, then fill in G1–G6. For G4, after the first 900-second token, call the tool at about 11 minutes, then after 16 minutes with no intervening call. Record whether each client refreshes proactively or after a 401 and whether it uses the rotated refresh token. After findings are accepted, disable the flag, restore the worker setting, remove `mcp_spike:*` Redis keys, and disconnect the test clients as directed in the prompt. None of those staging operations has been performed here.
