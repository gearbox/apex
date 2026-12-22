"""Migration 075 (audio analysis jobs, ``analyzer``, ``analysis_source``): round trip and guard."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.core.enums import (
    AudioAnalysisErrorCode,
    AudioAnalysisJobKind,
    AudioAnalysisJobStatus,
    AudioAnalysisSource,
)
from tests.integration.test_migration_065 import (
    _alembic,
    _exists,
    _rolled_back,
    _run_alembic,
    fresh_database_url,  # noqa: F401 - pytest fixture
)
from tests.integration.test_migration_068 import _seed_audio
from tests.integration.test_migration_073 import _column, _constraint_rows

if TYPE_CHECKING:
    from types import ModuleType

    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

_JOB = """INSERT INTO audio_analysis_jobs
    (id, user_id, product_id, audio_version_id, upload_id, kind, duration_ms, status)
    VALUES (:job, :user, 'synthara', :audio, :asset, 'musical', 1000, 'queued')"""

_ANALYSIS = """INSERT INTO library_audio_analyses (id, upload_id, source, beats, sections)
    VALUES (:analysis, :asset, :source, '[]', '[]')"""

_INDEXES = {
    "uq_audio_analysis_jobs_active_upload",
    "uq_audio_analysis_jobs_active_output",
    "ix_audio_analysis_jobs_status_created",
    "ix_audio_analysis_jobs_user_created",
}


def _revision() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "alembic/versions/075_audio_analysis_jobs.py"
    spec = importlib.util.spec_from_file_location("revision_075", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_frozen_lists_match_the_enums_of_today() -> None:
    revision = _revision()

    assert set(revision.JOB_KINDS) == {kind.value for kind in AudioAnalysisJobKind}
    assert set(revision.JOB_STATUSES) == {status.value for status in AudioAnalysisJobStatus}
    assert set(revision.JOB_ERROR_CODES) == {code.value for code in AudioAnalysisErrorCode}
    assert set(revision.ANALYSIS_SOURCES) == {source.value for source in AudioAnalysisSource}


async def _indexes(connection: AsyncConnection) -> set[str]:
    rows = await connection.execute(
        text("SELECT indexname FROM pg_indexes WHERE tablename = 'audio_analysis_jobs'")
    )
    return {row[0] for row in rows}


async def _check_names(connection: AsyncConnection, table: str) -> set[str]:
    return set(await _constraint_rows(connection, table, "c"))


async def test_up_down_up_keeps_what_was_there_and_check_is_clean(
    fresh_database_url: str,  # noqa: F811
) -> None:
    url = fresh_database_url
    _alembic(url, "upgrade", "074")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_audio(connection)
            ids["analysis"] = uuid4()
            await connection.execute(text(_ANALYSIS), {**ids, "source": "suno"})
            assert not await _exists(connection, "audio_analysis_jobs")
            assert not await _column(connection, "library_audio_analyses", "analyzer")
            assert not await _column(connection, "studio_track_audio", "analysis_source")

        _alembic(url, "upgrade", "075")
        async with engine.begin() as connection:
            assert await _exists(connection, "audio_analysis_jobs")
            assert await _column(connection, "library_audio_analyses", "analyzer")
            assert await _column(connection, "studio_track_audio", "analysis_source")
            assert await _indexes(connection) >= _INDEXES
            # What was there is untouched: a Suno analysis has no analyzer, an audio version no
            # choice (automatic).
            kept = await connection.execute(
                text("SELECT source, analyzer FROM library_audio_analyses WHERE id = :analysis"),
                ids,
            )
            assert [tuple(row) for row in kept] == [("suno", None)]
            chosen = await connection.execute(
                text("SELECT analysis_source FROM studio_track_audio WHERE id = :audio"), ids
            )
            assert [row[0] for row in chosen] == [None]
            await connection.execute(text(_JOB), {**ids, "job": uuid4()})

        _alembic(url, "downgrade", "074")
        async with engine.connect() as connection:
            assert not await _exists(connection, "audio_analysis_jobs")
            assert not await _column(connection, "library_audio_analyses", "analyzer")
            assert not await _column(connection, "studio_track_audio", "analysis_source")
            assert "ck_library_audio_analyses_analyzer" not in await _check_names(
                connection, "library_audio_analyses"
            )
            assert "ck_studio_track_audio_analysis_source" not in await _check_names(
                connection, "studio_track_audio"
            )
            survivors = await connection.execute(text("SELECT source FROM library_audio_analyses"))
            assert survivors.scalars().all() == ["suno"]

        _alembic(url, "upgrade", "075")
        async with engine.connect() as connection:
            assert await _exists(connection, "audio_analysis_jobs")
        _alembic(url, "upgrade", "head")
        checked = _run_alembic(url, "check")
        assert checked.returncode == 0, checked.stderr
    finally:
        await engine.dispose()


async def test_an_existing_apex_analysis_stops_the_upgrade_and_changes_nothing(
    fresh_database_url: str,  # noqa: F811
) -> None:
    url = fresh_database_url
    _alembic(url, "upgrade", "074")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_audio(connection)
            ids["analysis"] = uuid4()
            await connection.execute(text(_ANALYSIS), {**ids, "source": "apex"})

        refused = _run_alembic(url, "upgrade", "075")

        assert refused.returncode != 0
        assert "library_audio_analyses already holds 'apex' rows" in refused.stderr
        assert "delete them" in refused.stderr
        async with engine.connect() as connection:
            assert not await _exists(connection, "audio_analysis_jobs")
            assert not await _column(connection, "library_audio_analyses", "analyzer")
            assert not await _column(connection, "studio_track_audio", "analysis_source")
            version = await connection.scalar(text("SELECT version_num FROM alembic_version"))
            assert version == "074"

        # After the cache rows are deleted (they are a cache), the upgrade goes through.
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM library_audio_analyses"))
        _alembic(url, "upgrade", "075")
        async with engine.connect() as connection:
            assert await _exists(connection, "audio_analysis_jobs")
    finally:
        await engine.dispose()


async def test_the_tables_of_a_migrated_database_have_the_constraints_the_models_name(
    db_engine: AsyncEngine,
) -> None:
    async with _rolled_back(db_engine) as connection:
        checks = await _check_names(connection, "audio_analysis_jobs")
        foreign_keys = await _constraint_rows(connection, "audio_analysis_jobs", "f")

        assert checks >= {
            "ck_audio_analysis_jobs_one_asset",
            "ck_audio_analysis_jobs_kind",
            "ck_audio_analysis_jobs_duration",
            "ck_audio_analysis_jobs_status",
            "ck_audio_analysis_jobs_error_code_value",
            "ck_audio_analysis_jobs_error_code",
            "ck_audio_analysis_jobs_attempts",
            "ck_audio_analysis_jobs_lease",
            "ck_audio_analysis_jobs_lease_pair",
        }
        assert await _indexes(connection) >= _INDEXES
        # The audio version and the analysis are only provenance (SET NULL); the asset and the
        # owner take the job with them (CASCADE).
        actions = {name: action for name, (action, _definition) in foreign_keys.items() if name}
        assert actions["fk_audio_analysis_jobs_audio"] == "n"
        assert actions["fk_audio_analysis_jobs_analysis"] == "n"
        assert actions["audio_analysis_jobs_upload_id_fkey"] == "c"
        assert actions["audio_analysis_jobs_output_id_fkey"] == "c"
        assert actions["audio_analysis_jobs_user_id_fkey"] == "c"


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "UPDATE library_audio_analyses SET source = 'apex' WHERE id = :analysis",
            "ck_library_audio_analyses_analyzer",
        ),
        (
            "UPDATE library_audio_analyses SET analyzer = 'x' WHERE id = :analysis",
            "ck_library_audio_analyses_analyzer",
        ),
        (
            "UPDATE studio_track_audio SET analysis_source = 'both' WHERE id = :audio",
            "ck_studio_track_audio_analysis_source",
        ),
    ],
)
async def test_the_analyzer_and_the_choice_have_backstops(
    db_engine: AsyncEngine, statement: str, constraint: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        ids["analysis"] = uuid4()
        await connection.execute(text(_ANALYSIS), {**ids, "source": "suno"})

        with pytest.raises(IntegrityError, match=constraint):
            await connection.execute(text(statement), ids)


async def test_a_job_outlives_its_audio_version_and_its_analysis_but_not_its_asset(
    db_engine: AsyncEngine,
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids: dict[str, Any] = await _seed_audio(connection)
        ids.update(job=uuid4(), analysis=uuid4())
        await connection.execute(text(_ANALYSIS), {**ids, "source": "suno"})
        await connection.execute(text(_JOB), ids)
        await connection.execute(
            text("UPDATE audio_analysis_jobs SET analysis_id = :analysis WHERE id = :job"), ids
        )

        await connection.execute(
            text("DELETE FROM library_audio_analyses WHERE id = :analysis"), ids
        )
        await connection.execute(text("DELETE FROM studio_track_audio WHERE id = :audio"), ids)
        kept = await connection.execute(
            text("SELECT audio_version_id, analysis_id FROM audio_analysis_jobs WHERE id = :job"),
            ids,
        )
        assert [tuple(row) for row in kept] == [(None, None)]

        # The audio version is gone, so its hold can go, and then the asset: the job goes with it.
        await connection.execute(text("DELETE FROM library_asset_holds WHERE id = :hold"), ids)
        await connection.execute(text("DELETE FROM user_images WHERE id = :asset"), ids)
        remaining = await connection.scalar(
            text("SELECT count(*) FROM audio_analysis_jobs WHERE id = :job"), ids
        )
        assert remaining == 0
