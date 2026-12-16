# Tests

Scope: test fixtures, concurrency checks, and assertions in `tests/`.

## Invariants

## Testing

```bash
# Run all tests
pytest -v

# Run with coverage
pytest --cov=src --cov-report=term-missing

# Run specific test file
pytest tests/unit/studio/test_timeline_architecture.py -v
```

- **Fixtures**: Use `tmp_path` for filesystem tests, factory fixtures for models
- **Async tests**: `pytest-asyncio` with `asyncio_mode = "auto"` (no `@pytest.mark.asyncio` needed)
- **Mocking R2**: Use `moto[s3]` for S3-compatible storage mocks
- **Schema validation**: Test via `msgspec.json.decode` to exercise constraint validation
- **An assertion never has the same expression on both sides** (`assert f(x) == f(x)`, `assert Value(1) == Value(1)`): it passes for any `f` and tests `dataclass`, not our code. For determinism, bind two calls to two names (`first = f(x)`, `second = f(x)`, `assert first == second`); for value equality, build the sides differently and add the negative case. `rg -n --pcre2 "assert (.+) == \1\s*$" tests` must find nothing.
- **A concurrency test proves a specific session is blocked, then never leaves it behind.** The racing request reports its backend pid first (`tests.db_locks.backend_pid`, same session as its work) and the test waits on exactly that backend (`wait_until_blocked(engine, pid)`; `wait_until_blocked_by(engine, holder_pid)` when only the lock holder is known) - never on "some session has `wait_event_type = 'Lock'`". The probe runs in `AUTOCOMMIT`: `pg_stat_activity` is cached for the length of a transaction, so polling inside one transaction never sees a backend that starts waiting later. Every racing task is awaited (`asyncio.gather(task, return_exceptions=True)` in a `finally`) **after** the session block that holds the lock has exited, so a failure is one clean `FAILED` and the fixture teardown never meets a live transaction.
- **Layout tests check tracked source, not directories**: a stale `__pycache__` left by another checkout makes a directory "exist". Assert on `rglob("*.py")`, never on `.exists` of a package that was removed.

---


## Gotchas

- Architecture tests should assert stable rule text, not historical decision labels.

## Tests that guard this

- `tests/unit/test_agent_docs.py`
