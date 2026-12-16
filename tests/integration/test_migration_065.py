"""Migration 065: Suno generation.

``upgrade → downgrade 064 → upgrade`` on a **fresh database** (created for this module and dropped
afterwards), the names the design depends on, every CHECK with a row that violates it, the
``ON DELETE`` rules of the two tables, and the downgrade's own rules. The migration never imports
application code.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.core.enums import (
    SunoGenerationStatus,
    SunoSongStatus,
    SunoVoiceSource,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

_ROOT = Path(__file__).resolve().parents[2]
_PATH = _ROOT / "alembic" / "versions" / "065_suno_generation.py"

_GENERATION_CHECKS = {
    "ck_studio_suno_generations_status",
    "ck_studio_suno_generations_voice_source",
    "ck_studio_suno_generations_revision",
    "ck_studio_suno_generations_attempts",
    "ck_studio_suno_generations_error_code",
    "ck_studio_suno_generations_suno_code",
    "ck_studio_suno_generations_finished",
    "ck_studio_suno_generations_queued_unsubmitted",
    "ck_studio_suno_generations_submitted_at",
}
_SONG_CHECKS = {
    "ck_studio_suno_songs_status",
    "ck_studio_suno_songs_position",
    "ck_studio_suno_songs_duration",
}
_USAGE_KINDS_065 = {
    "chat_message",
    "memory_draft",
    "run",
    "suno_import",
    "suno_generation",
}


def _run_alembic(database_url: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, "-m", "alembic", *arguments],
        capture_output=True,
        text=True,
        check=False,
        cwd=_ROOT,
        env={**os.environ, "DATABASE_URL": database_url, "DEBUG": "false"},
    )


def _alembic(database_url: str, *arguments: str) -> None:
    result = _run_alembic(database_url, *arguments)
    assert result.returncode == 0, (
        f"alembic {' '.join(arguments)} failed:\n{result.stdout}\n{result.stderr}"
    )


@pytest.fixture
async def fresh_database_url(db_engine: AsyncEngine, test_database_url: str) -> AsyncGenerator[str]:
    """An empty database on the test server, dropped again afterwards."""
    name = f"apex_mig065_{uuid4().hex[:16]}"
    admin = db_engine.execution_options(isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(test_database_url).set(database=name).render_as_string(hide_password=False)
    finally:
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


async def _constraints(connection: AsyncConnection, table: str) -> dict[str, tuple[str, str]]:
    rows = await connection.execute(
        text(
            "SELECT conname, contype::text, pg_get_constraintdef(oid) "
            "FROM pg_constraint WHERE conrelid = to_regclass(:table) AND contype <> 'n'"
        ),
        {"table": table},
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def _indexes(connection: AsyncConnection, table: str) -> dict[str, str]:
    rows = await connection.execute(
        text("SELECT indexname, indexdef FROM pg_indexes WHERE tablename = :table"),
        {"table": table},
    )
    return {row[0]: row[1] for row in rows}


async def _exists(connection: AsyncConnection, table: str) -> bool:
    return (
        await connection.execute(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": table})
    ).scalar_one()


async def _columns(connection: AsyncConnection, table: str) -> set[str]:
    rows = await connection.execute(
        text("SELECT column_name FROM information_schema.columns WHERE table_name = :table"),
        {"table": table},
    )
    return {row[0] for row in rows}


async def _assert_upgraded(url: str, expected_usage_kinds: set[str] | None = None) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            generations = await _constraints(connection, "studio_suno_generations")
            generation_indexes = await _indexes(connection, "studio_suno_generations")
            generation_columns = await _columns(connection, "studio_suno_generations")
            songs = await _constraints(connection, "studio_suno_songs")
            song_indexes = await _indexes(connection, "studio_suno_songs")
            song_columns = await _columns(connection, "studio_suno_songs")
            artists = await _constraints(connection, "studio_artists")
            ledger = await _constraints(connection, "studio_usage")
    finally:
        await engine.dispose()

    assert {name for name, (kind, _) in generations.items() if kind == "c"} == _GENERATION_CHECKS
    assert {name for name, (kind, _) in songs.items() if kind == "c"} == _SONG_CHECKS
    for member in SunoGenerationStatus:  # the migration's frozen lists and the enums agree
        assert f"'{member.value}'" in generations["ck_studio_suno_generations_status"][1]
    for source in SunoVoiceSource:
        assert f"'{source.value}'" in generations["ck_studio_suno_generations_voice_source"][1]
    for song_status in SunoSongStatus:
        assert f"'{song_status.value}'" in songs["ck_studio_suno_songs_status"][1]
    # Pin the CHECK only at 065; later migrations may add usage kinds.
    if expected_usage_kinds is not None:
        assert set(re.findall(r"'([^']+)'", ledger["ck_studio_usage_kind"][1])) == (
            expected_usage_kinds
        )
    assert "ck_studio_artists_suno_voice_id" in artists

    owner = generations["fk_studio_suno_generations_track_owner"][1]
    assert owner.startswith("FOREIGN KEY (track_id, user_id, product_id)")
    assert "ON DELETE CASCADE" in owner
    for name in (
        "fk_studio_suno_generations_plan_version",
        "fk_studio_suno_generations_lyrics_version",
    ):
        assert "ON DELETE SET NULL" in generations[name][1], name
    assert generations["uq_studio_suno_generations_user_idempotency"][1] == (
        "UNIQUE (user_id, idempotency_key)"
    )
    assert songs["fk_studio_suno_songs_generation"][1] == (
        "FOREIGN KEY (generation_id, track_id) REFERENCES "
        "studio_suno_generations(id, track_id) ON DELETE CASCADE"
    )
    assert songs["uq_studio_suno_songs_owner_external_ref"][1] == (
        "UNIQUE (user_id, product_id, external_ref)"
    )
    assert songs["uq_studio_suno_songs_generation_position"][1] == (
        'UNIQUE (generation_id, "position")'
    )

    due = generation_indexes["ix_studio_suno_generations_due"]
    assert "USING btree (status, next_attempt_at) WHERE" in due
    assert "'queued'" in due
    assert "'submitted'" in due
    active = generation_indexes["ix_studio_suno_generations_active_owner"]
    assert "USING btree (user_id, product_id) WHERE" in active
    assert generation_indexes["ix_studio_suno_generations_track_created"].endswith(
        "USING btree (track_id, created_at DESC)"
    )
    assert song_indexes["ix_studio_suno_songs_track_created"].endswith(
        "USING btree (track_id, created_at DESC)"
    )
    assert "audio_version_id" not in song_columns  # "kept" is derived, never stored
    assert {"payload", "suno_code", "lease_expires_at", "attempts"} <= generation_columns


async def _assert_downgraded(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            revision = (
                await connection.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one()
            generations_exist = await _exists(connection, "studio_suno_generations")
            songs_exist = await _exists(connection, "studio_suno_songs")
            artist_columns = await _columns(connection, "studio_artists")
            artists = await _constraints(connection, "studio_artists")
            ledger = await _constraints(connection, "studio_usage")
    finally:
        await engine.dispose()

    assert revision == "064"
    assert (generations_exist, songs_exist) == (False, False)
    assert "suno_voice_id" not in artist_columns
    assert "ck_studio_artists_suno_voice_id" not in artists
    assert "suno_generation" not in ledger["ck_studio_usage_kind"][1]
    assert "suno_import" in ledger["ck_studio_usage_kind"][1]


async def test_upgrade_downgrade_upgrade_on_a_fresh_database(fresh_database_url: str) -> None:
    _alembic(fresh_database_url, "upgrade", "065")
    await _assert_upgraded(fresh_database_url, _USAGE_KINDS_065)

    _alembic(fresh_database_url, "downgrade", "064")
    await _assert_downgraded(fresh_database_url)

    _alembic(fresh_database_url, "upgrade", "head")
    await _assert_upgraded(fresh_database_url)
    # the models and the migrations agree after the round trip (``alembic check``)
    _alembic(fresh_database_url, "check")


# ---------------------------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------------------------


async def _seed_track(connection: AsyncConnection) -> dict[str, Any]:
    """A user with a project, one track and one plan version of it."""
    ids: dict[str, Any] = {
        name: uuid4() for name in ("user", "project", "track", "plan", "lyrics", "artist")
    }
    ids["email"] = f"mig065-{uuid4().hex}@example.com"
    statements = [
        (
            "INSERT INTO users (id, email, password_hash, product_id) "
            "VALUES (:user, :email, 'x', 'synthara')"
        ),
        (
            "INSERT INTO studio_artists (id, user_id, product_id, name) "
            "VALUES (:artist, :user, 'synthara', 'a')"
        ),
        (
            "INSERT INTO library_projects (id, user_id, product_id, name) "
            "VALUES (:project, :user, 'synthara', 'p')"
        ),
        (
            "INSERT INTO studio_project_profiles (library_project_id, user_id, product_id, "
            "release_kind) VALUES (:project, :user, 'synthara', 'album')"
        ),
        (
            "INSERT INTO studio_tracks (id, user_id, product_id, library_project_id, title, "
            "position) VALUES (:track, :user, 'synthara', :project, 't', 0)"
        ),
        (
            "INSERT INTO studio_document_versions (id, user_id, product_id, track_id, kind, "
            "version_number, schema_version, origin, content, content_hash) VALUES (:plan, :user, "
            "'synthara', :track, 'plan', 1, 2, 'user', '{}', repeat('a', 64))"
        ),
        (
            "INSERT INTO studio_document_versions (id, user_id, product_id, track_id, kind, "
            "version_number, based_on_plan_version_id, schema_version, origin, content, "
            "content_hash) VALUES (:lyrics, :user, 'synthara', :track, 'lyrics', 1, :plan, 1, "
            "'user', '{}', repeat('b', 64))"
        ),
    ]
    for statement in statements:
        await connection.execute(text(statement), ids)
    return ids


_GENERATION_COLUMNS = (
    "id, user_id, product_id, track_id, idempotency_key, request_hash, plan_version_id, "
    "lyrics_version_id, payload, voice_source, status, revision, attempts, next_attempt_at, "
    "error_code, suno_code, submitted_at, finished_at"
)


def _generation_values(ids: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "id": uuid4(),
        "user_id": ids["user"],
        "product_id": "synthara",
        "track_id": ids["track"],
        "idempotency_key": uuid4().hex,
        "request_hash": "h" * 64,
        "plan_version_id": ids["plan"],
        "lyrics_version_id": ids["lyrics"],
        "payload": "{}",
        "voice_source": "none",
        "status": "queued",
        "revision": 1,
        "attempts": 0,
        "next_attempt_at": "2026-01-01T00:00:00+00:00",
        "error_code": None,
        "suno_code": None,
        "submitted_at": None,
        "finished_at": None,
    }
    values.update(overrides)
    return values


async def _insert_generation(
    connection: AsyncConnection, ids: dict[str, Any], **overrides: Any
) -> UUID:
    values = _generation_values(ids, **overrides)
    casts = {
        "next_attempt_at": "CAST(CAST(:next_attempt_at AS text) AS timestamptz)",
        "submitted_at": "CAST(CAST(:submitted_at AS text) AS timestamptz)",
        "finished_at": "CAST(CAST(:finished_at AS text) AS timestamptz)",
        "payload": "CAST(:payload AS jsonb)",
    }
    columns = [column.strip() for column in _GENERATION_COLUMNS.split(",")]
    placeholders = ", ".join(casts.get(column, f":{column}") for column in columns)
    await connection.execute(
        text(
            f"INSERT INTO studio_suno_generations ({_GENERATION_COLUMNS}) "  # noqa: S608
            f"VALUES ({placeholders})"
        ),
        values,
    )
    return values["id"]


async def _insert_song(
    connection: AsyncConnection, ids: dict[str, Any], generation_id: UUID, **overrides: Any
) -> UUID:
    values: dict[str, Any] = {
        "id": uuid4(),
        "user_id": ids["user"],
        "generation_id": generation_id,
        "track_id": ids["track"],
        "external_ref": uuid4().hex,
        "position": 0,
        "status": "pending",
        "duration_ms": None,
    }
    values.update(overrides)
    await connection.execute(
        text(
            "INSERT INTO studio_suno_songs (id, user_id, product_id, generation_id, track_id, "
            "external_ref, position, status, duration_ms) VALUES (:id, :user_id, 'synthara', "
            ":generation_id, :track_id, :external_ref, :position, :status, :duration_ms)"
        ),
        values,
    )
    return values["id"]


@asynccontextmanager
async def _rolled_back(db_engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    async with db_engine.connect() as connection:
        transaction = await connection.begin()
        try:
            yield connection
        finally:
            await transaction.rollback()


_T = "2026-01-01T00:00:00+00:00"


@pytest.mark.parametrize(
    "allowed",
    [
        {"status": "queued"},
        {"status": "submitted", "submitted_at": _T},
        {"status": "succeeded", "submitted_at": _T, "finished_at": _T},
        # a failed row may have either: it failed during the submit, or after it
        {"status": "failed", "error_code": "suno_unavailable", "finished_at": _T},
        {
            "status": "failed",
            "error_code": "suno_generation_failed",
            "finished_at": _T,
            "submitted_at": _T,
        },
        {
            "status": "failed",
            "error_code": "suno_request_refused",
            "suno_code": "invalid_request",
            "finished_at": _T,
        },
    ],
    ids=["queued", "submitted", "succeeded", "failed-in-submit", "failed-after", "suno-code"],
)
async def test_the_database_admits_every_legal_state(
    db_engine: AsyncEngine, allowed: dict[str, Any]
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        await _insert_generation(connection, ids, **allowed)


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"status": "cancelled"}, "ck_studio_suno_generations_status"),
        ({"voice_source": "default"}, "ck_studio_suno_generations_voice_source"),
        ({"revision": 0}, "ck_studio_suno_generations_revision"),
        ({"attempts": -1}, "ck_studio_suno_generations_attempts"),
        ({"status": "failed", "finished_at": _T}, "ck_studio_suno_generations_error_code"),
        ({"error_code": "suno_unavailable"}, "ck_studio_suno_generations_error_code"),
        (
            {"status": "failed", "error_code": "x", "finished_at": _T, "suno_code": "Bad Code"},
            "ck_studio_suno_generations_suno_code",
        ),
        ({"suno_code": "invalid_request"}, "ck_studio_suno_generations_suno_code"),
        ({"status": "succeeded", "submitted_at": _T}, "ck_studio_suno_generations_finished"),
        ({"finished_at": _T}, "ck_studio_suno_generations_finished"),
        ({"submitted_at": _T}, "ck_studio_suno_generations_queued_unsubmitted"),
        ({"status": "submitted"}, "ck_studio_suno_generations_submitted_at"),
        (
            {"status": "succeeded", "finished_at": _T},
            "ck_studio_suno_generations_submitted_at",
        ),
    ],
)
async def test_the_database_refuses_each_broken_generation(
    db_engine: AsyncEngine, overrides: dict[str, Any], constraint: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        with pytest.raises(IntegrityError, match=constraint):
            await _insert_generation(connection, ids, **overrides)


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"status": "queued"}, "ck_studio_suno_songs_status"),
        ({"position": -1}, "ck_studio_suno_songs_position"),
        ({"duration_ms": 0}, "ck_studio_suno_songs_duration"),
    ],
)
async def test_the_database_refuses_each_broken_song(
    db_engine: AsyncEngine, overrides: dict[str, Any], constraint: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        generation = await _insert_generation(connection, ids)
        with pytest.raises(IntegrityError, match=constraint):
            await _insert_song(connection, ids, generation, **overrides)


async def test_a_song_belongs_to_its_generations_track(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        generation = await _insert_generation(connection, ids)
        other = uuid4()
        await connection.execute(
            text(
                "INSERT INTO studio_tracks (id, user_id, product_id, library_project_id, title, "
                "position) VALUES (:track, :user, 'synthara', :project, 'u', 1)"
            ),
            {**ids, "track": other},
        )

        with pytest.raises(IntegrityError, match="fk_studio_suno_songs_generation"):
            await _insert_song(connection, ids, generation, track_id=other)


async def test_a_song_and_its_position_are_unique(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        generation = await _insert_generation(connection, ids)
        await _insert_song(connection, ids, generation, external_ref="song-1")
        async with connection.begin_nested() as savepoint:
            with pytest.raises(IntegrityError, match="uq_studio_suno_songs_owner_external_ref"):
                await _insert_song(connection, ids, generation, external_ref="song-1", position=1)
            await savepoint.rollback()
        with pytest.raises(IntegrityError, match="uq_studio_suno_songs_generation_position"):
            await _insert_song(connection, ids, generation, external_ref="song-2")


@pytest.mark.parametrize("voice", ["v" * 65, "voice id", "voice\n", "", "v_1"])
async def test_the_database_refuses_a_voice_id_of_the_wrong_shape(
    db_engine: AsyncEngine, voice: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        # the CHECK, or for 65 characters the column's own length
        with pytest.raises(DBAPIError, match=r"ck_studio_artists_suno_voice_id|too long"):
            await connection.execute(
                text("UPDATE studio_artists SET suno_voice_id = :voice WHERE id = :artist"),
                {**ids, "voice": voice},
            )


async def test_a_well_formed_voice_id_is_stored(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        await connection.execute(
            text("UPDATE studio_artists SET suno_voice_id = :voice WHERE id = :artist"),
            {**ids, "voice": "8f0f1c3e-6a5b-4d2c-9e8f-1a2b3c4d5e6f"},
        )


async def test_deleting_a_version_nulls_the_pin_and_deleting_the_track_cascades(
    db_engine: AsyncEngine,
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        generation = await _insert_generation(connection, ids)
        await _insert_song(connection, ids, generation)

        await connection.execute(
            text("DELETE FROM studio_document_versions WHERE id = :lyrics"), ids
        )
        pins = (
            await connection.execute(
                text(
                    "SELECT plan_version_id, lyrics_version_id FROM studio_suno_generations "
                    "WHERE id = :id"
                ),
                {"id": generation},
            )
        ).one()
        assert pins == (ids["plan"], None)

        await connection.execute(text("DELETE FROM studio_tracks WHERE id = :track"), ids)
        remaining = (
            await connection.execute(
                text(
                    "SELECT (SELECT count(*) FROM studio_suno_generations WHERE user_id = :user)"
                    " + (SELECT count(*) FROM studio_suno_songs WHERE user_id = :user)"
                ),
                ids,
            )
        ).scalar_one()
        assert remaining == 0


async def test_deleting_a_user_removes_the_generations_and_songs(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_track(connection)
        generation = await _insert_generation(connection, ids)
        await _insert_song(connection, ids, generation)

        await connection.execute(text("DELETE FROM users WHERE id = :user"), ids)

        for table in ("studio_suno_generations", "studio_suno_songs"):
            count = (
                await connection.execute(
                    text(f"SELECT count(*) FROM {table} WHERE user_id = :user"),  # noqa: S608
                    ids,
                )
            ).scalar_one()
            assert count == 0, table


async def test_the_downgrade_drops_only_the_generation_ledger_rows(
    fresh_database_url: str,
) -> None:
    _alembic(fresh_database_url, "upgrade", "065")
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_track(connection)
            generation = await _insert_generation(connection, ids)
            await _insert_song(connection, ids, generation)
            for kind in ("run", "suno_import", "suno_generation"):
                await connection.execute(
                    text(
                        "INSERT INTO studio_usage (id, user_id, product_id, kind) "
                        "VALUES (:id, :user, 'synthara', :kind)"
                    ),
                    {"id": uuid4(), "user": ids["user"], "kind": kind},
                )

        _alembic(fresh_database_url, "downgrade", "064")
        await _assert_downgraded(fresh_database_url)

        async with engine.connect() as connection:
            kinds = {
                row[0] for row in await connection.execute(text("SELECT kind FROM studio_usage"))
            }
            versions = (
                await connection.execute(text("SELECT count(*) FROM studio_document_versions"))
            ).scalar_one()
    finally:
        await engine.dispose()

    assert kinds == {"run", "suno_import"}
    assert versions == 2  # the track's documents are untouched


def test_revision_chain() -> None:
    source = _PATH.read_text()
    assert 'revision: str = "065"' in source
    assert 'down_revision: str | Sequence[str] | None = "064"' in source


def test_the_migration_never_imports_application_code() -> None:
    tree = ast.parse(_PATH.read_text())
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not {name for name in imported if name == "src" or name.startswith("src.")}
