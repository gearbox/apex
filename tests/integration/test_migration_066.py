"""Migration 066, its downgrade and its database backstops."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.db.models.studio import StudioRun
from src.studio.run_requests import RunInputs
from src.studio.services.run_kinds.base import require_inputs
from tests.integration.test_migration_065 import (
    _alembic,
    _exists,
    _rolled_back,
    _run_alembic,
    _seed_track,
    fresh_database_url,  # noqa: F401 - pytest fixture
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


async def _seed_audio(connection: AsyncConnection) -> dict[str, Any]:
    ids = await _seed_track(connection)
    ids.update({name: uuid4() for name in ("audio", "hold", "asset", "timeline", "board", "run")})
    for statement in (
        """INSERT INTO user_images
           (id, user_id, product_id, storage_key, original_filename, content_type, size_bytes,
            format, duration_ms, is_thumbnail, expires_at)
           VALUES (:asset, :user, 'synthara', :email, 'audio.mp3', 'audio/mpeg', 1000, 'mp3', 1000, false, now() + interval '1 day')""",
        """INSERT INTO library_asset_holds (id, user_id, product_id, upload_id, holder_kind, holder_id)
           VALUES (:hold, :user, 'synthara', :asset, 'studio.track_audio', :audio)""",
        """INSERT INTO studio_track_audio
           (id, user_id, product_id, track_id, version_number, origin, hold_id, duration_ms, plan_version_id)
           VALUES (:audio, :user, 'synthara', :track, 1, 'upload', :hold, 1000, :plan)""",
        """INSERT INTO studio_audio_timelines
           (id, user_id, product_id, track_id, audio_version_id, version_number, origin,
            schema_version, content, content_hash, is_complete)
           VALUES (:timeline, :user, 'synthara', :track, :audio, 1, 'user', 1,
                   '{}', repeat('t', 64), true)""",
    ):
        await connection.execute(text(statement), ids)
    return ids


_BOARD = """INSERT INTO studio_storyboards
    (id, user_id, product_id, track_id, audio_version_id, timeline_id, version_number, origin,
     schema_version, content, content_hash, is_complete)
    VALUES (:board, :user, 'synthara', :track, :audio, :timeline, :number, :origin, 1,
            '{}', repeat('c', 64), true)"""

_RUN = """INSERT INTO studio_runs
    (id, user_id, product_id, track_id, kind, status, idempotency_key, request_hash,
     request, inputs, model_key, price_tokens, finished_at)
    VALUES (:run, :user, 'synthara', :track, :kind, 'succeeded', :email, repeat('r', 64),
            '{}', CAST(:inputs AS jsonb), 'model', 1, now())"""


async def test_up_down_up_and_pre_066_inputs(fresh_database_url: str) -> None:  # noqa: F811
    url = fresh_database_url
    _alembic(url, "upgrade", "065")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_track(connection)
            inputs = json.dumps(
                {
                    "plan_version_id": str(ids["plan"]),
                    "lyrics_version_id": None,
                    "language": "en",
                }
            )
            run = uuid4()
            await connection.execute(
                text(_RUN), ids | {"run": run, "kind": "lyrics", "inputs": inputs}
            )
            before = await connection.scalar(
                text("SELECT inputs::text FROM studio_runs WHERE id = :id"), {"id": run}
            )
        _alembic(url, "upgrade", "066")
        _alembic(url, "downgrade", "065")
        async with engine.connect() as connection:
            assert not await _exists(connection, "studio_storyboards")
            assert not await _exists(connection, "library_audio_analyses")
        _alembic(url, "upgrade", "066")
        async with engine.connect() as connection:
            assert await _exists(connection, "studio_storyboards")
            assert await _exists(connection, "library_audio_analyses")
            after = await connection.scalar(
                text("SELECT inputs::text FROM studio_runs WHERE id = :id"), {"id": run}
            )
            assert before == after
            assert require_inputs(StudioRun(kind="lyrics", inputs=json.loads(after))) == RunInputs(
                plan_version_id=ids["plan"], language="en"
            )
    finally:
        await engine.dispose()


@pytest.mark.parametrize("blocked_by", ["storyboard", "run"])
async def test_downgrade_refuses_user_work(fresh_database_url: str, blocked_by: str) -> None:  # noqa: F811
    url = fresh_database_url
    _alembic(url, "upgrade", "066")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_audio(connection)
            if blocked_by == "storyboard":
                await connection.execute(text(_BOARD), ids | {"number": 1, "origin": "user"})
            else:
                await connection.execute(text(_RUN), ids | {"kind": "storyboard", "inputs": "{}"})
        refused = _run_alembic(url, "downgrade", "065")
        assert refused.returncode != 0
        assert "Cannot downgrade 066 while storyboards or storyboard runs exist" in refused.stderr
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ("NULL, 'suno', 68, 4, '[]', '[]'", "one_asset"),
        (":asset, 'other', 68, 4, '[]', '[]'", "source"),
        (":asset, 'suno', 0, 4, '[]', '[]'", "bpm"),
        (":asset, 'suno', 68, 17, '[]', '[]'", "time_signature"),
        (":asset, 'suno', 68, 4, to_jsonb(repeat('a', 262144)), '[]'", "beats_size"),
        (":asset, 'suno', 68, 4, '[]', to_jsonb(repeat('a', 262144))", "sections_size"),
    ],
)
async def test_analysis_checks(db_engine: AsyncEngine, values: str, constraint: str) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        query = text(
            "INSERT INTO library_audio_analyses (id, upload_id, source, bpm, time_signature, beats, sections) "  # noqa: S608 - fixed test SQL
            f"VALUES (:board, {values})"
        )
        with pytest.raises(IntegrityError, match=f"ck_library_audio_analyses_{constraint}"):
            await connection.execute(query, ids)


@pytest.mark.parametrize(
    ("number", "origin", "constraint"),
    [(0, "user", "number"), (1, "aligner", "origin")],
)
async def test_storyboard_checks(
    db_engine: AsyncEngine, number: int, origin: str, constraint: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        with pytest.raises(IntegrityError, match=f"ck_studio_storyboards_{constraint}"):
            await connection.execute(text(_BOARD), ids | {"number": number, "origin": origin})


@pytest.mark.parametrize(
    ("kind", "updates", "constraint"),
    [
        ("wrong", "", "kind"),
        ("storyboard", ", result_plan_version_id = :plan", "result_by_kind"),
        ("storyboard", ", result_lyrics_version_id = :lyrics", "result_by_kind"),
        ("lyrics", ", result_storyboard_id = :board", "result_by_kind"),
    ],
)
async def test_run_kind_checks(
    db_engine: AsyncEngine,
    kind: str,
    updates: str,
    constraint: str,
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        await connection.execute(text(_BOARD), ids | {"number": 1, "origin": "director"})
        await connection.execute(text(_RUN), ids | {"kind": "storyboard", "inputs": "{}"})
        with pytest.raises(IntegrityError, match=f"ck_studio_runs_{constraint}"):
            await connection.execute(
                text(f"UPDATE studio_runs SET kind = :kind{updates} WHERE id = :run"),  # noqa: S608 - fixed test SQL
                ids | {"kind": kind},
            )


async def test_timeline_no_action_and_audio_cascade(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        await connection.execute(text(_BOARD), ids | {"number": 1, "origin": "user"})
        async with connection.begin_nested() as savepoint:
            with pytest.raises(IntegrityError, match="fk_studio_storyboards_timeline"):
                await connection.execute(
                    text("DELETE FROM studio_audio_timelines WHERE id = :timeline"), ids
                )
            await savepoint.rollback()
        await connection.execute(text("DELETE FROM studio_track_audio WHERE id = :audio"), ids)
        assert (
            await connection.scalar(
                text("SELECT id FROM studio_storyboards WHERE id = :board"), ids
            )
            is None
        )
        assert (
            await connection.scalar(
                text("SELECT id FROM studio_audio_timelines WHERE id = :timeline"), ids
            )
            is None
        )
