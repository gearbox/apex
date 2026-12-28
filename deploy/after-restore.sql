-- Run by restore.sh on a restored database, before it goes live. Everyone signs in again.
-- A backup brings back credentials that were revoked or used after it was taken. This clears what
-- SessionTerminationService.terminate_all clears for one user, plus unused email links.
-- Access tokens and content cookies are not in the database: see revoke-sessions.lua.
-- tests/integration/test_after_restore.py fails when a new kind of credential is missing here.
BEGIN;
DELETE FROM public.refresh_tokens;
DELETE FROM public.password_reset_tokens;
DELETE FROM public.email_verification_tokens;
DELETE FROM public.mcp_oauth_tokens;
DELETE FROM public.mcp_oauth_grants;
DELETE FROM public.push_subscriptions;
COMMIT;
