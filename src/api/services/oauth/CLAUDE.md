# OAuth sign-in

Scope: Google sign-in and OIDC account linking in `src/api/services/oauth/` and `src/api/routes/oauth.py`; contract `docs/contracts/oauth-contract.md`.

## Invariants

15. **OAuth sign-in** — server-side OIDC code flow (Google today) in `src/api/services/oauth/`, routes in `src/api/routes/oauth.py`, identities in `user_identities` (`UserIdentity`, `password_hash` is nullable for OAuth-only users). Per-product clients via `ProductConfig.oauth_clients` → `Settings.google_oauth_client_*_{slug}` + `api_public_url_{slug}` (the only redirect_uri source); `OAuthProviderRegistry.is_enabled` gates `/authorize` and `product-info`. State/handoff/ticket are single-use Redis values (`oauth:flow|handoff|signup:*`, `GETDEL`) bound to the `apex_oauth_tx` cookie; tokens are minted only at `/exchange` and `/complete-signup`; the callback commits DB writes **before** writing the handoff. Unknown identities create **no rows** until `complete-signup` (legal acceptance first). A same-email local account is linked (verified: password and sessions kept) or, if its email was never verified, **claimed**: `UserRepository.claim_unverified_email` (conditional UPDATE — sets `email_verified_at`, clears `password_hash`) then `SessionTerminationService.terminate_all`, all before the callback commit; `identity_conflict` is checked *before* any claim, and `AuthService.issue_session` waits out the revocation epoch's second so the exchange token isn't born revoked. There is no `account_exists_unverified` error. Self-closure deletes identities; admin deactivation keeps them. Contract: `docs/contracts/oauth-contract.md`.


## Gotchas

- Linking trusts `email_verified_at`, so it must always mean the current address: `User.email` never changes after signup.
- Unknown identities create no account rows before legal acceptance at signup.

## Tests that guard this

- `tests/unit/test_oauth_routes_http.py`
