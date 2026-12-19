"""The 074 result column and active-run indexes round-trip without losing history."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.integration.test_migration_065 import (
    _alembic,
    _run_alembic,
    _seed_track,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


async def _insert_promo(
    connection: AsyncConnection,
    ids: dict[str, Any],
    *,
    status: str = "queued",
    result_text: str | None = None,
    result_promo: str | None = None,
    finished: bool = False,
) -> Any:
    run_id = uuid4()
    await connection.execute(
        text(
            "INSERT INTO studio_runs "
            "(id, product_id, user_id, track_id, kind, status, idempotency_key, request_hash, "
            "request, inputs, model_key, price_tokens, result_text, result_promo, finished_at) "
            "VALUES (:id, 'synthara', :user, :track, 'promo', :status, :key, :hash, "
            "'{}'::jsonb, '{}'::jsonb, 'test-model', 1, :result_text, "
            "CAST(:result_promo AS jsonb), "
            "CASE WHEN :finished THEN CURRENT_TIMESTAMP ELSE NULL END)"
        ),
        {
            "id": run_id,
            "user": ids["user"],
            "track": ids["track"],
            "status": status,
            "key": f"promo-{run_id}",
            "hash": "a" * 64,
            "result_text": result_text,
            "result_promo": result_promo,
            "finished": finished,
        },
    )
    return run_id


async def _assert_violates(connection: AsyncConnection, constraint: str, **values: Any) -> None:
    with pytest.raises(IntegrityError) as raised:
        async with connection.begin_nested():
            await _insert_promo(connection, values["ids"], **values["overrides"])
    assert constraint in str(raised.value.orig)


@pytest.fixture
async def fresh_promo_database_url(
    db_engine: AsyncEngine, test_database_url: str
) -> AsyncGenerator[str]:
    """An empty database on the integration server, dropped after the schema round trip."""
    name = f"apex_promo_{uuid4().hex[:16]}"
    admin = db_engine.execution_options(isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(test_database_url).set(database=name).render_as_string(hide_password=False)
    finally:
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


async def test_074_checks_results_and_refuses_then_round_trips_downgrade(
    fresh_promo_database_url: str,
) -> None:
    _alembic(fresh_promo_database_url, "upgrade", "073")
    engine = create_async_engine(fresh_promo_database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_track(connection)
    finally:
        await engine.dispose()

    _alembic(fresh_promo_database_url, "upgrade", "head")
    engine = create_async_engine(fresh_promo_database_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT data_type FROM information_schema.columns "
                        "WHERE table_name = 'studio_runs' AND column_name = 'result_promo'"
                    )
                )
            ).scalar_one()
            checks = (
                await connection.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                        "WHERE conrelid = 'studio_runs'::regclass AND contype = 'c'"
                    )
                )
            ).all()
            indexes = (
                await connection.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'studio_runs'"
                    )
                )
            ).all()
        assert columns == "jsonb"
        check_map = dict(checks)
        assert "result_promo IS NULL" in check_map["ck_studio_runs_result_by_kind"]
        promo_result_check = check_map["ck_studio_runs_promo_result"]
        assert "'succeeded'" in promo_result_check and "'promo'" in promo_result_check
        assert "result_promo IS NOT NULL" in promo_result_check
        assert (
            "jsonb_typeof(result_promo) = 'object'"
            in check_map["ck_studio_runs_result_promo_shape"]
        )
        index_map = dict(indexes)
        track_index = index_map["uq_studio_runs_one_active_per_track"]
        assert "shot_prompt" in track_index and "promo" in track_index and "status" in track_index
        promo_index = index_map["uq_studio_runs_one_active_promo"]
        assert all(value in promo_index for value in ("promo", "queued", "running", "status"))

        async with engine.connect() as connection:
            await _assert_violates(
                connection,
                "ck_studio_runs_result_by_kind",
                ids=ids,
                overrides={"result_text": "not a promo result"},
            )
            await _assert_violates(
                connection,
                "ck_studio_runs_promo_result",
                ids=ids,
                overrides={"status": "succeeded", "finished": True},
            )
            await _assert_violates(
                connection,
                "ck_studio_runs_result_promo_shape",
                ids=ids,
                overrides={"result_promo": "[]"},
            )

        async with engine.begin() as connection:
            promo_id = await _insert_promo(connection, ids)
    finally:
        await engine.dispose()

    failed = _run_alembic(fresh_promo_database_url, "downgrade", "073")
    assert failed.returncode != 0
    assert "Cannot downgrade 074 while promo runs exist" in failed.stdout + failed.stderr

    engine = create_async_engine(fresh_promo_database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM studio_runs WHERE id = :id"), {"id": promo_id}
            )
    finally:
        await engine.dispose()

    _alembic(fresh_promo_database_url, "downgrade", "073")
    engine = create_async_engine(fresh_promo_database_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            columns = (
                await connection.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'studio_runs'"
                    )
                )
            ).scalars()
            indexes = (
                await connection.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_studio_runs_one_active_per_track'"
                    )
                )
            ).scalar_one()
        assert "result_promo" not in set(columns)
        assert "shot_prompt" in indexes and "promo" not in indexes
    finally:
        await engine.dispose()

    _alembic(fresh_promo_database_url, "upgrade", "head")
    _alembic(fresh_promo_database_url, "check")
