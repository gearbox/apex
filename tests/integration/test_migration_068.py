"""Migration 068 (shot takes and picks), its downgrade and its database backstops."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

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
    """A user, a track and one audio version with its hold and a storyboard."""
    ids = await _seed_track(connection)
    ids.update(
        {
            name: uuid4()
            for name in ("audio", "hold", "asset", "timeline", "board", "shot", "other_shot")
        }
    )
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
        """INSERT INTO studio_storyboards
           (id, user_id, product_id, track_id, audio_version_id, timeline_id, version_number,
            origin, schema_version, content, content_hash, is_complete)
           VALUES (:board, :user, 'synthara', :track, :audio, :timeline, 1, 'user', 1,
                   '{}', repeat('c', 64), true)""",
    ):
        await connection.execute(text(statement), ids)
    return ids


_TAKE = """INSERT INTO studio_shot_takes
    (id, user_id, product_id, request_id, audio_version_id, shot_id, storyboard_id, fingerprint, status,
     job_id, error_code, mode, prompt, prompt_source, reference_ids, reference_count, duration_s,
     resolution, aspect_ratio, quoted_tokens)
    VALUES (:take, :user, 'synthara', :request_id, :audio, :shot, :board, repeat('f', 64), :status,
            :job_id, :error_code, :mode, :prompt, :prompt_source, CAST(:refs AS uuid[]),
            :reference_count, :duration_s, :resolution, '16:9', :quoted)"""

_DEFAULTS: dict[str, Any] = {
    "status": "queued",
    "job_id": None,
    "error_code": None,
    "mode": "t2v",
    "prompt": "A shot.",
    "prompt_source": "template",
    "refs": [],
    "reference_count": 0,
    "duration_s": 4,
    "resolution": "720p",
    "quoted": 10,
}


def _take_values(ids: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {**ids, **_DEFAULTS, "take": uuid4(), "key": f"k-{uuid4().hex}", **changes}


async def _insert_job(
    connection: AsyncConnection, ids: dict[str, Any], *, status: str = "completed"
) -> Any:
    job = uuid4()
    await connection.execute(
        text(
            """INSERT INTO generation_jobs
               (id, user_id, product_id, provider, name, status, generation_type, prompt)
               VALUES (:job, :user, 'synthara', 'alibaba', 'job', :status, 't2v', 'p')"""
        ),
        {"job": job, "user": ids["user"], "status": status},
    )
    return job


async def _insert_take(
    connection: AsyncConnection, ids: dict[str, Any], **changes: Any
) -> dict[str, Any]:
    values = _take_values(ids, **changes)
    await connection.execute(
        text(
            """INSERT INTO studio_take_requests
               (id, user_id, product_id, idempotency_key, request_hash, storyboard_id)
               VALUES (:request, :user, 'synthara', :key, repeat('h', 64), :board)
               ON CONFLICT (user_id, idempotency_key) DO NOTHING"""
        ),
        {**values, "request": uuid4()},
    )
    values["request_id"] = await connection.scalar(
        text(
            "SELECT id FROM studio_take_requests WHERE user_id = :user AND idempotency_key = :key"
        ),
        values,
    )
    assert values["request_id"] is not None
    await connection.execute(text(_TAKE), values)
    return values


async def _insert_pick(
    connection: AsyncConnection, ids: dict[str, Any], take: dict[str, Any]
) -> dict[str, Any]:
    """A pick of ``take`` with a hold of its own on a second asset."""
    values = {
        **ids,
        "pick": uuid4(),
        "pick_hold": uuid4(),
        "pick_asset": uuid4(),
        "pick_key": f"pick-{uuid4().hex}",
        "take": take["take"],
        "shot": take["shot"],
    }
    await connection.execute(
        text(
            """INSERT INTO user_images
               (id, user_id, product_id, storage_key, original_filename, content_type, size_bytes,
                format, is_thumbnail, expires_at)
               VALUES (:pick_asset, :user, 'synthara', :pick_key, 'clip.mp4', 'video/mp4', 10,
                       'mp4', false, now() + interval '1 day')"""
        ),
        values,
    )
    await connection.execute(
        text(
            """INSERT INTO library_asset_holds
               (id, user_id, product_id, upload_id, holder_kind, holder_id)
               VALUES (:pick_hold, :user, 'synthara', :pick_asset, 'studio.shot_pick', :pick)"""
        ),
        values,
    )
    await connection.execute(
        text(
            """INSERT INTO studio_shot_picks
               (id, user_id, product_id, audio_version_id, shot_id, take_id, hold_id)
               VALUES (:pick, :user, 'synthara', :audio, :shot, :take, :pick_hold)"""
        ),
        values,
    )
    return values


async def test_up_down_up_keeps_jobs_and_defaults_the_flag(fresh_database_url: str) -> None:  # noqa: F811
    url = fresh_database_url
    _alembic(url, "upgrade", "067")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_track(connection)
            job = await _insert_job(connection, ids)
        _alembic(url, "upgrade", "068")
        async with engine.connect() as connection:
            assert await _exists(connection, "studio_shot_takes")
            assert await _exists(connection, "studio_shot_picks")
            assert await _exists(connection, "studio_take_requests")
            hidden = await connection.scalar(
                text("SELECT hidden_from_library FROM generation_jobs WHERE id = :id"), {"id": job}
            )
            assert hidden is False
        _alembic(url, "downgrade", "067")
        async with engine.connect() as connection:
            assert not await _exists(connection, "studio_shot_takes")
            assert not await _exists(connection, "studio_shot_picks")
            assert not await _exists(connection, "studio_take_requests")
            columns = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'generation_jobs' AND column_name = 'hidden_from_library'"
                )
            )
            assert columns.first() is None
        _alembic(url, "upgrade", "068")
        async with engine.connect() as connection:
            assert await _exists(connection, "studio_shot_takes")
            assert await _exists(connection, "studio_take_requests")
            survivors = await connection.scalar(
                text("SELECT count(*) FROM generation_jobs WHERE id = :id"), {"id": job}
            )
            assert survivors == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize("blocked_by", ["take", "pick"])
async def test_downgrade_refuses_while_takes_or_picks_exist(
    fresh_database_url: str,  # noqa: F811
    blocked_by: str,
) -> None:
    url = fresh_database_url
    _alembic(url, "upgrade", "068")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_audio(connection)
            take = await _insert_take(connection, ids, shot=ids["shot"])
            if blocked_by == "pick":
                await connection.execute(
                    text("UPDATE studio_shot_takes SET status = 'submitted' WHERE id = :take"),
                    take,
                )
                await _insert_pick(connection, ids, take)
        refused = _run_alembic(url, "downgrade", "067")
        assert refused.returncode != 0
        assert (
            "Cannot downgrade 068 while shot takes, take requests, picks or shot_prompt runs exist"
            in refused.stderr
        )
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"status": "gone"}, "status"),
        ({"mode": "i2v"}, "mode"),
        ({"resolution": "4k"}, "resolution"),  # ck_studio_shot_takes_resolution
        ({"prompt_source": "robot"}, "prompt_source"),
        ({"prompt": ""}, "prompt_length"),
        ({"prompt": "x" * 4097}, "prompt_length"),
        (
            {"reference_count": 9, "mode": "r2v", "refs": "NINE"},
            "reference_count",
        ),
        ({"duration_s": 0}, "duration"),
        ({"quoted": -1}, "quoted_tokens"),
        ({"mode": "r2v"}, "mode_refs"),
        ({"reference_count": 1, "mode": "r2v", "refs": []}, "reference_ids"),
        ({"status": "queued", "job_id": "JOB"}, "job_by_status"),
        ({"status": "failed", "error_code": "internal_error", "job_id": "JOB"}, "job_by_status"),
        ({"status": "failed", "error_code": None}, "error_code"),
        ({"status": "queued", "error_code": "internal_error"}, "error_code"),
        ({"status": "failed", "error_code": "exploded"}, "error_code_value"),
    ],
)
async def test_take_checks(
    db_engine: AsyncEngine, changes: dict[str, Any], constraint: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        values = dict(changes)
        if values.get("job_id") == "JOB":
            values["job_id"] = await _insert_job(connection, ids)
        if values.get("refs") == "NINE":
            values["refs"] = [uuid4() for _ in range(9)]
        with pytest.raises(IntegrityError, match=f"ck_studio_shot_takes_{constraint}"):
            await _insert_take(connection, ids, shot=ids["shot"], **values)


async def test_a_submitted_take_may_have_lost_its_job(db_engine: AsyncEngine) -> None:
    """The job is ``ON DELETE SET NULL``: a take whose job went away reads as expired."""
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        job = await _insert_job(connection, ids)
        take = await _insert_take(connection, ids, shot=ids["shot"], status="submitted", job_id=job)
        await connection.execute(text("DELETE FROM generation_jobs WHERE id = :job"), {"job": job})
        row = (
            await connection.execute(
                text("SELECT status, job_id FROM studio_shot_takes WHERE id = :take"), take
            )
        ).one()
        assert (row[0], row[1]) == ("submitted", None)


async def test_a_job_belongs_to_one_take(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        job = await _insert_job(connection, ids)
        await _insert_take(connection, ids, shot=ids["shot"], status="submitted", job_id=job)
        with pytest.raises(IntegrityError, match="uq_studio_shot_takes_job"):
            await _insert_take(
                connection, ids, shot=ids["other_shot"], status="submitted", job_id=job
            )


async def test_one_request_makes_one_take_per_shot(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        await _insert_take(connection, ids, shot=ids["shot"], key="same")
        await _insert_take(connection, ids, shot=ids["other_shot"], key="same")
        with pytest.raises(IntegrityError, match="uq_studio_shot_takes_request_shot"):
            await _insert_take(connection, ids, shot=ids["shot"], key="same")


async def test_deleting_the_storyboard_keeps_the_take(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        take = await _insert_take(connection, ids, shot=ids["shot"])
        await connection.execute(text("DELETE FROM studio_storyboards WHERE id = :board"), ids)
        kept = await connection.scalar(
            text("SELECT storyboard_id FROM studio_shot_takes WHERE id = :take"), take
        )
        assert kept is None
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM studio_shot_takes WHERE id = :take"), take
            )
            == 1
        )


async def test_a_picked_take_cannot_be_deleted(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        take = await _insert_take(connection, ids, shot=ids["shot"], status="submitted")
        await _insert_pick(connection, ids, take)
        async with connection.begin_nested() as savepoint:
            with pytest.raises(IntegrityError, match="fk_studio_shot_picks_take"):
                await connection.execute(
                    text("DELETE FROM studio_shot_takes WHERE id = :take"), take
                )
            await savepoint.rollback()


async def test_a_pick_names_a_take_of_its_own_shot(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        take = await _insert_take(connection, ids, shot=ids["shot"], status="submitted")
        with pytest.raises(IntegrityError, match="fk_studio_shot_picks_take"):
            await _insert_pick(connection, ids, take | {"shot": ids["other_shot"]})


async def test_one_pick_per_shot(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        first = await _insert_take(connection, ids, shot=ids["shot"], status="submitted")
        second = await _insert_take(connection, ids, shot=ids["shot"], status="submitted")
        await _insert_pick(connection, ids, first)
        with pytest.raises(IntegrityError, match="uq_studio_shot_picks_shot"):
            await _insert_pick(connection, ids, second)


async def test_the_audio_cascade_removes_takes_and_picks_together(db_engine: AsyncEngine) -> None:
    """One statement removes both; the pick's hold row stays (the service releases it)."""
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        take = await _insert_take(connection, ids, shot=ids["shot"], status="submitted")
        pick = await _insert_pick(connection, ids, take)
        await connection.execute(text("DELETE FROM studio_track_audio WHERE id = :audio"), ids)
        assert await connection.scalar(text("SELECT count(*) FROM studio_shot_takes")) == 0
        assert await connection.scalar(text("SELECT count(*) FROM studio_shot_picks")) == 0
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM library_asset_holds WHERE id = :pick_hold"), pick
            )
            == 1
        )


async def test_a_picks_hold_cannot_be_deleted_under_it(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        take = await _insert_take(connection, ids, shot=ids["shot"], status="submitted")
        pick = await _insert_pick(connection, ids, take)
        async with connection.begin_nested() as savepoint:
            with pytest.raises(IntegrityError, match="fk_studio_shot_picks_hold"):
                await connection.execute(
                    text("DELETE FROM library_asset_holds WHERE id = :pick_hold"), pick
                )
            await savepoint.rollback()


async def test_the_owner_of_a_take_is_the_owner_of_its_audio(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        stranger = uuid4()
        await connection.execute(
            text(
                "INSERT INTO users (id, email, password_hash, product_id) "
                "VALUES (:id, :email, 'x', 'synthara')"
            ),
            {"id": stranger, "email": f"stranger-{uuid4().hex}@example.com"},
        )
        with pytest.raises(IntegrityError, match="fk_studio_shot_takes_audio_owner"):
            await _insert_take(connection, ids | {"user": stranger}, shot=ids["shot"])


# -- the shot_prompt run kind (studio_runs) -------------------------------------------------------------

_RUN = """INSERT INTO studio_runs
    (id, user_id, product_id, track_id, kind, status, idempotency_key, request_hash, request,
     inputs, model_key, price_tokens, result_text, finished_at)
    VALUES (:run, :user, 'synthara', :track, :kind, CAST(:status AS varchar), :run_key,
            repeat('r', 64), '{}',
            CAST(:inputs AS jsonb), 'model', 1, :result_text,
            CASE WHEN CAST(:status AS varchar) IN ('succeeded', 'failed', 'cancelled') THEN now() END)"""


def _run_values(ids: dict[str, Any], **changes: Any) -> dict[str, Any]:
    storyboard, shot = uuid4(), uuid4()
    return {
        **ids,
        "run": uuid4(),
        "kind": "shot_prompt",
        "status": "queued",
        "run_key": f"run-{uuid4().hex}",
        "inputs": f'{{"storyboard_id": "{storyboard}", "shot_id": "{shot}", "audio_version_id": "{ids["audio"]}"}}',
        "result_text": None,
        **changes,
    }


async def _insert_run(
    connection: AsyncConnection, ids: dict[str, Any], **changes: Any
) -> dict[str, Any]:
    values = _run_values(ids, **changes)
    await connection.execute(text(_RUN), values)
    return values


async def test_a_shot_prompt_run_is_a_run_kind_and_may_hold_text(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        await _insert_run(connection, ids, status="succeeded", result_text="A heron lifts off.")
        assert (
            await connection.scalar(
                text("SELECT result_text FROM studio_runs WHERE kind = 'shot_prompt'")
            )
            == "A heron lifts off."
        )


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"kind": "other"}, "kind"),
        ({"kind": "plan", "inputs": "null", "result_text": "x"}, "result_by_kind"),
        ({"status": "succeeded"}, "shot_prompt_text"),
        ({"status": "succeeded", "result_text": "x" * 4097}, "result_text_length"),
        ({"status": "succeeded", "result_text": ""}, "result_text_length"),
    ],
)
async def test_the_run_checks_of_the_shot_prompt_kind(
    db_engine: AsyncEngine, changes: dict[str, Any], constraint: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        if changes.get("inputs") == "null":
            changes = {**changes, "inputs": None}
        with pytest.raises(IntegrityError, match=f"ck_studio_runs_{constraint}"):
            await _insert_run(connection, ids, **changes)


async def test_a_shot_prompt_run_does_not_hold_the_track_but_one_runs_per_shot(
    db_engine: AsyncEngine,
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        planner = await _insert_run(connection, ids, kind="plan", inputs=None)
        first = await _insert_run(connection, ids)
        # Another shot of the same track, and a planner run beside it: both are allowed.
        await _insert_run(connection, ids)
        async with connection.begin_nested() as savepoint:
            with pytest.raises(IntegrityError, match="uq_studio_runs_one_active_per_track"):
                await _insert_run(connection, ids, kind="lyrics", inputs="{}")
            await savepoint.rollback()
        # The same shot twice is the one thing refused among shot prompts.
        async with connection.begin_nested() as savepoint:
            with pytest.raises(IntegrityError, match="uq_studio_runs_one_active_shot_prompt"):
                await _insert_run(connection, ids, inputs=first["inputs"])
            await savepoint.rollback()
        # Once it finished the shot is free again.
        await connection.execute(
            text(
                "UPDATE studio_runs SET status = 'failed', error_code = 'x', finished_at = now() "
                "WHERE id = :run"
            ),
            first,
        )
        await _insert_run(connection, ids, inputs=first["inputs"])
        assert planner["run"] is not None


async def test_the_downgrade_refuses_while_a_shot_prompt_run_exists_and_restores_the_old_checks(
    fresh_database_url: str,  # noqa: F811
) -> None:
    url = fresh_database_url
    _alembic(url, "upgrade", "068")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_audio(connection)
            await _insert_run(connection, ids)
        refused = _run_alembic(url, "downgrade", "067")
        assert refused.returncode != 0
        assert "shot_prompt runs exist" in refused.stderr
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM studio_runs WHERE kind = 'shot_prompt'"))
        _alembic(url, "downgrade", "067")
        async with engine.connect() as connection:
            columns = await connection.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'studio_runs' AND column_name = 'result_text'"
                )
            )
            assert columns.first() is None
        async with engine.begin() as connection:
            ids = await _seed_audio(connection)
            values = _run_values(ids)
            with pytest.raises(IntegrityError, match="ck_studio_runs_kind"):
                await connection.execute(
                    text(
                        "INSERT INTO studio_runs (id, user_id, product_id, track_id, kind, status, "
                        "idempotency_key, request_hash, request, inputs, model_key, price_tokens) "
                        "VALUES (:run, :user, 'synthara', :track, :kind, 'queued', :run_key, "
                        "repeat('r', 64), '{}', CAST(:inputs AS jsonb), 'model', 1)"
                    ),
                    values,
                )
    finally:
        await engine.dispose()
