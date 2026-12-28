# Background workers

Scope: worker lifecycle and process behavior in `src/workers/`.

## Invariants

## Background Workers

All periodic background loops (token cleanup, Aisha/Grok job polling, GPU provisioning, orphan/billing reconciliation, health snapshots) subclass `PeriodicWorker` (`src/workers/base.py`), which owns the uniform lifecycle: `start`/`stop` with graceful drain, jittered sleeps, a heartbeat (`last_tick_at`/`last_tick_duration_ms`), and an optional Redis-backed leader lease (`LeaderLease`, same file) so only one process ticks in multi-worker Granian deployments. Business logic stays in each worker's `run_once`; constructor DI signatures are unchanged (no service-locator).

- **Leader lease**: owned (per-instance token, `SET NX EX` acquire + compare-and-swap renew/release), TTL = `max(3 × interval, 90s)`, key `{environment}:worker:{name}:lease` (built by `lease_key`, `src/workers/base.py` — single construction site, namespaced by `Settings.environment` so staging and production can never elect a shared leader). Fails CLOSED on Redis errors: a process that cannot verify its leadership does not act as leader, except within a short post-renewal grace window where its key is provably still live in Redis. Fail-open would let any process with a broken Redis connection promote itself to leader of every worker at once — the failure mode this design prevents. The lease namespacing does not extend to the rest of the Redis keyspace (pub/sub channels, `rate_limit:`, `sse_ticket:`, etc. are still global) — see the `LeaderLease` docstring.
- **`WORKER_MODE`** (env, `Settings.worker_mode`): `all` (default) starts every worker alongside the API; `api_only` starts none, for a process that only serves HTTP while workers run elsewhere. `asgi_workers > 1` with `WORKER_MODE=all` requires `REDIS_URL` (enforced by a `Settings` startup validator) — without it every Granian process would run every worker with no leader election.
- **Liveness**: `WorkerHeartbeatChecker` (`src/api/services/health/checkers/workers.py`, category `ComponentCategory.workers`) reports a worker stale if it's running, holds the leader lease, and hasn't ticked within `max(3 × interval, 120s)` (with a startup grace period for workers that haven't ticked yet). Non-leader and stopped workers are never reported stale. Registered into the same `HealthCheckRegistry` surfaced at `/v1/admin/health`.
- **Account erasure** (`src/workers/account_erasure.py`): erases accounts `ACCOUNT_ERASURE_DELAY_DAYS` after **their owner** closed them (`users.closed_at`; an admin's deactivation never sets it). Files go before rows, because the user row is what makes a failed erasure run again. A GPU session whose instance isn't confirmed destroyed (`vastai_instance_destroyed_at`) blocks it, and the orphan sweep keeps trying for closed accounts, past its horizon. A failure fails the tick on purpose, so the heartbeat reports it. **A new table that points at a user must cascade**, be set to null, or be listed in `tests/unit/test_account_erasure_schema.py`. A new place for user files must be under `users/{id}/`.
- **Push dispatcher** (`src/workers/push_dispatcher.py`): fans out real-time events as Web Push notifications. Deliberately does **not** subclass `PeriodicWorker` — it's a long-lived Redis Pub/Sub read loop (`psubscribe("user:*")` + `subscribe("system:broadcast")`), not a tick — but reuses the same `LeaderLease` so only one process holds the subscription in multi-worker deployments. Starts only when `Settings.push_enabled` (VAPID keys + `REDIS_URL` all set). See §15b of `docs/BACKEND_API_REFERENCE.md` for the event → notification mapping and wire contract.

## Locks

- Worker actions are guarded by the environment-scoped Redis leader lease.

## Gotchas

- Lease keys are environment-scoped; the rest of the Redis keyspace is not.

## Tests that guard this

- `tests/unit/test_periodic_worker.py`
- `tests/unit/test_worker_mode.py`
- `tests/unit/test_worker_heartbeat_checker.py`
