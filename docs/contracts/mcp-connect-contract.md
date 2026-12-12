# Frontend Contract — Connecting an MCP Client (consent page and Connected apps)

> **Audience:** `gearbox/apex-frontend`.
> **Backend source:** branch `feat/mcp-m1-oauth-core` (migration `069_mcp_oauth`).
> **Authority:** `gen:api` (OpenAPI `schema.json`) is authoritative for **types**. This document is authoritative for **semantics**: the redirect sequence, what the pages must show, and error UX.

---

## 0. Summary

A user adds `https://<api host>/mcp` as a custom connector in an MCP client (claude.ai on web or mobile, Claude Code). The client signs the user in through our own OAuth server. The frontend owns two screens:

1. **The consent page** at `/connect/authorize` under the product's frontend origin (the path is the backend's `MCP_CONSENT_FRONTEND_PATH`). It shows who is asking and takes approve or deny.
2. **Connected apps** (in account settings): the list of apps with access, and disconnect.

The client talks to `/oauth/*` and `/mcp` by itself. The frontend calls only the four `/v1/mcp/...` endpoints below, with the user's normal bearer token.

### Availability

MCP is switched on per deployment, for both products. Everything here answers **`404 not_found`** when it is off, and also when the request is not addressed to the product's configured API host (`API_PUBLIC_URL_<PRODUCT>`). Call these endpoints on that host, not through another hostname or a proxy that rewrites `Host`.

Browser MCP clients are opt-in: configure their exact bare origins in `MCP_ALLOWED_ORIGINS`. Those origins receive CORS access only on `/mcp`, the MCP metadata documents, `/oauth/register`, `/oauth/token` and `/oauth/revoke`; the product API CORS policy is unchanged. The default is empty, so browser clients need this setting before they can call MCP directly.

---

## 1. Sequence

```
MCP client                 API (api.<brand>)                        Frontend (<brand>)
──────────                 ─────────────────                        ──────────────────
POST /mcp                  401 + WWW-Authenticate
reads discovery documents, registers itself
opens a browser at  ─────► GET /oauth/authorize
                           302 ───────────────────────────────────► /connect/authorize?request=<id>
                                                                    sign in if needed, then return
                           GET  /v1/mcp/authorization-requests/<id> ◄─ show client, redirect, scopes
                           POST .../<id>/decision                   ◄─ approve | deny
                           200 {redirect_to} ─────────────────────► window.location.assign(redirect_to)
receives the code  ◄────────────────────────────────────────────────
POST /oauth/token          access + refresh tokens
POST /mcp                  works
```

---

## 2. Types

```ts
type McpRedirectKind = "web" | "loopback" | "app";

interface McpClientOut {
  name: string | null;          // what the client calls itself: untrusted text
  verified: boolean;
  verified_name: string | null; // set exactly when verified is true
  redirect: { kind: McpRedirectKind; host: string }; // for "app", host is the URL scheme
}

interface McpAuthorizationRequestOut {
  request_id: string;
  client: McpClientOut;
  scopes: string[];             // today always ["studio:read"]
  expires_at: string;           // ISO 8601
}

interface McpDecisionIn  { decision: "approve" | "deny" }
interface McpDecisionOut { redirect_to: string }

interface McpConnectionOut {
  grant_id: string;             // UUID
  client: McpClientOut;
  scopes: string[];
  connected_at: string;
  last_used_at: string;
}
```

Errors use the usual envelope: `{ "error", "message", "status_code", "detail" }`.

---

## 3. The consent page

### 3.1 What arrives in the URL

| Query | Meaning | What to do |
|---|---|---|
| `?request=<id>` | A request waiting for a decision | Load it (§3.3) |
| `?error=<code>` | The authorization request was refused before it could be trusted: `invalid_client`, `invalid_redirect_uri` or `invalid_request` | Show "This connection could not be started. Remove the connector in your app and add it again." There is nothing to approve and nowhere to send the user. |

### 3.2 Sign in, then return

The page needs a signed-in user. If there is none, keep the full URL (the `request` id), send the user to sign-in, and come back to it. A request lives **10 minutes**; after that it answers 404 and the user starts again from their MCP client.

### 3.3 `GET /v1/mcp/authorization-requests/{request_id}`

```http
GET /v1/mcp/authorization-requests/8Qm3…
Authorization: Bearer <access token>
```

```json
{
  "request_id": "8Qm3…",
  "client": {
    "name": "Claude",
    "verified": true,
    "verified_name": "Claude",
    "redirect": { "kind": "web", "host": "claude.ai" }
  },
  "scopes": ["studio:read"],
  "expires_at": "2026-12-12T10:42:00Z"
}
```

| Status | `error` | Meaning |
|---|---|---|
| 401 | `unauthorized` | Sign in (§3.2) |
| 404 | `mcp_request_not_found` | Expired, already answered, or another product's: "Start again from your app" |
| 404 | `not_found` | MCP is not served here |

### 3.4 What the page must show

- **Who is asking.** If `verified`, show `verified_name` with a verified badge. If not, show `name` (or "An unnamed app" when `null`) marked **unverified**. `name` is chosen by whoever registered the client: render it as plain text and never treat it as proof of identity.
- **Where the result goes**, from `client.redirect`:

  | `kind` | Suggested wording |
  |---|---|
  | `web` | "You will be sent to **<host>**" |
  | `loopback` | "An app on this computer" |
  | `app` | "An app on your device (**<host>**)" |

  Claude Code uses a loopback redirect, so it shows as unverified. That is intended.
- **What it can do.** `studio:read` is read-only access to the signed-in account and its studio. Word it that way: today the one tool reports the display name, the product and the number of artists, projects and tracks, and later read-only tools use the same scope.
- **Approve** and **Deny** buttons.

### 3.5 `POST /v1/mcp/authorization-requests/{request_id}/decision`

```http
POST /v1/mcp/authorization-requests/8Qm3…/decision
Authorization: Bearer <access token>
Content-Type: application/json

{ "decision": "approve" }
```

```json
{ "redirect_to": "https://claude.ai/api/mcp/auth_callback?code=mcp_ac_…&state=…&iss=https%3A%2F%2Fapi.synthara.app" }
```

Navigate the whole page to `redirect_to` (`window.location.assign`), for approve **and** deny: it carries the result back to the client. Do not log it or send it to analytics, since it holds a one-time code. For a `loopback` or `app` redirect the page may stay open; say "You can close this tab".

A request is decided **once**: disable both buttons while the call is running.

| Status | `error` | Meaning |
|---|---|---|
| 400 | `bad_request` | The body is not `{"decision": "approve" \| "deny"}` |
| 401 | `unauthorized` | Sign in. If an approve raced with logout-all or another session termination, the request remains available; sign in again and retry approve. |
| 404 | `mcp_request_not_found` | Expired or already answered |
| 428 | `legal_acceptance_required` | vex only: run the re-acceptance flow ([legal contract](legal-documents-contract.md) §4), refresh the token, send the decision again. The request has not been used. |

---

## 4. Connected apps

### 4.1 `GET /v1/mcp/connections`

```json
[
  {
    "grant_id": "0198f3a2-…",
    "client": {
      "name": "Claude",
      "verified": true,
      "verified_name": "Claude",
      "redirect": { "kind": "web", "host": "claude.ai" }
    },
    "scopes": ["studio:read"],
    "connected_at": "2026-12-12T10:33:00Z",
    "last_used_at": "2026-12-12T12:34:00Z"
  }
]
```

Newest first, not paginated, `[]` when there are none. `last_used_at` moves when the client renews its token (about hourly while in use), not on every tool call. `client.redirect` is the client's first registered redirect URI. Name and badge follow §3.4.

### 4.2 `DELETE /v1/mcp/connections/{grant_id}`

`204`, no body. The app loses access at once.

| Status | `error` | Meaning |
|---|---|---|
| 401 | `unauthorized` | Sign in |
| 404 | `mcp_connection_not_found` | Already gone: reload the list |
| 428 | `legal_acceptance_required` | vex only, as in §3.5 |

### 4.3 Entries also disappear without a disconnect

- The user logs out of all sessions, changes or resets the password, or closes the account. A plain log out of one browser changes nothing.
- The same registered app is approved again: the new entry replaces the old one. An app that registers itself anew (for example after it was removed and added again) shows as a second entry until it is disconnected or expires.
- The app has not renewed its token for 30 days.
- The app revokes its own access, or presents an old token a second time.
