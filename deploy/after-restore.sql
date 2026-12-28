-- Run by restore.sh on a restored database, before it goes live. Everyone signs in again.
-- A backup brings back credentials that were revoked or used after it was taken.
-- tests/integration/test_after_restore.py lists every table that holds one.
BEGIN;
DELETE FROM public.refresh_tokens;
DELETE FROM public.password_reset_tokens;
DELETE FROM public.email_verification_tokens;
DELETE FROM public.mcp_oauth_tokens;
COMMIT;
