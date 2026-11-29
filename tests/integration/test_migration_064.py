"""Migration 064: the Suno link.

``upgrade → downgrade 063 → upgrade`` on a **fresh database** (created for this module and dropped
afterwards), the names the design depends on (looked up in ``pg_constraint`` / ``pg_indexes``), the
downgrade's own rules, and no drift between the models and the migration. The migration never
imports application code.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.core.enums import (
    ExternalLinkStatus,
    ExternalProvider,
    StudioTrackAudioOrigin,
    StudioUsageKind,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

_ROOT = Path(__file__).resolve().parents[2]
_PATH = _ROOT / "alembic" / "versions" / "064_suno_link.py"

# The kinds 064's CHECK admits. Later revisions widen it (065 adds ``suno_generation``).
_KINDS_AT_064 = ("chat_message", "memory_draft", "run", "suno_import")
_LINK_CONSTRAINTS = {
    # name -> contype
    "external_account_links_pkey": "p",
    "external_account_links_user_id_fkey": "f",
    "uq_external_account_links_owner_provider": "u",
    "ck_external_account_links_provider": "c",
    "ck_external_account_links_status": "c",
}
_LEDGER_CONSTRAINTS = {
    # name -> contype
    "studio_usage_pkey": "p",
    "studio_usage_user_id_fkey": "f",
    "ck_studio_usage_kind": "c",
}
_OLD_LEDGER_CONSTRAINTS = {
    "studio_llm_usage_pkey": "p",
    "studio_llm_usage_user_id_fkey": "f",
    "ck_studio_llm_usage_kind": "c",
}


def _run_alembic(database_url: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the real Alembic command line against ``database_url``."""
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
    name = f"apex_mig064_{uuid4().hex[:16]}"
    admin = db_engine.execution_options(isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(test_database_url).set(database=name).render_as_string(hide_password=False)
    finally:
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


async def _constraints(connection: AsyncConnection, table: str) -> dict[str, tuple[str, str]]:
    """``name -> (contype, definition)`` of one table, from ``pg_constraint``."""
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


async def _columns(
    connection: AsyncConnection, table: str
) -> dict[str, tuple[str, int | None, str]]:
    """``column -> (data_type, max length, is_nullable)``."""
    rows = await connection.execute(
        text(
            "SELECT column_name, data_type, character_maximum_length, is_nullable "
            "FROM information_schema.columns WHERE table_name = :table"
        ),
        {"table": table},
    )
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


async def _exists(connection: AsyncConnection, table: str) -> bool:
    return (
        await connection.execute(text("SELECT to_regclass(:name) IS NOT NULL"), {"name": table})
    ).scalar_one()


async def _revision(connection: AsyncConnection) -> str:
    return (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()


async def _assert_upgraded(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            revision = await _revision(connection)
            old_exists = await _exists(connection, "studio_llm_usage")
            ledger = await _constraints(connection, "studio_usage")
            ledger_indexes = await _indexes(connection, "studio_usage")
            links = await _constraints(connection, "external_account_links")
            link_indexes = await _indexes(connection, "external_account_links")
            audio = await _constraints(connection, "studio_track_audio")
            audio_indexes = await _indexes(connection, "studio_track_audio")
            audio_columns = await _columns(connection, "studio_track_audio")
    finally:
        await engine.dispose()

    for origin in StudioTrackAudioOrigin:
        assert f"'{origin.value}'" in audio["ck_studio_track_audio_origin"][1]
    external = audio["ck_studio_track_audio_external"][1]
    assert "external_provider IS NOT NULL" in external
    assert "(external_provider IS NULL) = (external_ref IS NULL)" in external
    assert audio_indexes["ix_studio_track_audio_external"].endswith(
        "USING btree (user_id, product_id, external_provider, external_ref) "
        "WHERE (external_ref IS NOT NULL)"
    )
    assert audio_columns["external_provider"] == ("character varying", 16, "YES")
    assert audio_columns["external_ref"] == ("character varying", 64, "YES")

    assert {name: kind for name, (kind, _) in links.items()} == _LINK_CONSTRAINTS
    assert links["uq_external_account_links_owner_provider"][1] == (
        "UNIQUE (user_id, product_id, provider)"
    )
    assert "ON DELETE CASCADE" in links["external_account_links_user_id_fkey"][1]
    for provider in ExternalProvider:  # the migration's frozen lists and the enums agree
        assert f"'{provider.value}'" in links["ck_external_account_links_provider"][1]
    for status in ExternalLinkStatus:
        assert f"'{status.value}'" in links["ck_external_account_links_status"][1]
    assert set(link_indexes) == {
        "external_account_links_pkey",
        "uq_external_account_links_owner_provider",
        "ix_external_account_links_product_id",
    }
    assert revision == "064"
    assert old_exists is False
    assert {name: kind for name, (kind, _) in ledger.items()} == _LEDGER_CONSTRAINTS
    for kind in _KINDS_AT_064:  # the migration's frozen list
        assert f"'{kind}'" in ledger["ck_studio_usage_kind"][1]
        assert kind in {member.value for member in StudioUsageKind}  # and the enum knows them
    assert set(ledger_indexes) == {"studio_usage_pkey", "ix_studio_usage_window"}
    assert ledger_indexes["ix_studio_usage_window"].endswith(
        "USING btree (user_id, product_id, kind, created_at)"
    )


async def _assert_downgraded(url: str) -> None:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            revision = await _revision(connection)
            new_exists = await _exists(connection, "studio_usage")
            links_exist = await _exists(connection, "external_account_links")
            audio = await _constraints(connection, "studio_track_audio")
            audio_indexes = await _indexes(connection, "studio_track_audio")
            audio_columns = await _columns(connection, "studio_track_audio")
            ledger = await _constraints(connection, "studio_llm_usage")
            ledger_indexes = await _indexes(connection, "studio_llm_usage")
    finally:
        await engine.dispose()

    assert revision == "063"
    assert new_exists is False
    assert links_exist is False
    assert "ck_studio_track_audio_external" not in audio
    assert "'suno'" not in audio["ck_studio_track_audio_origin"][1]
    assert "ix_studio_track_audio_external" not in audio_indexes
    assert not {"external_provider", "external_ref"} & set(audio_columns)
    assert {name: kind for name, (kind, _) in ledger.items()} == _OLD_LEDGER_CONSTRAINTS
    assert "suno_import" not in ledger["ck_studio_llm_usage_kind"][1]
    assert set(ledger_indexes) == {"studio_llm_usage_pkey", "ix_studio_llm_usage_window"}


async def test_upgrade_downgrade_upgrade_on_a_fresh_database(fresh_database_url: str) -> None:
    _alembic(fresh_database_url, "upgrade", "064")
    await _assert_upgraded(fresh_database_url)

    _alembic(fresh_database_url, "downgrade", "063")
    await _assert_downgraded(fresh_database_url)

    _alembic(fresh_database_url, "upgrade", "064")
    await _assert_upgraded(fresh_database_url)

    _alembic(fresh_database_url, "upgrade", "head")
    # the models and the migrations agree after the round trip (``alembic check``)
    _alembic(fresh_database_url, "check")


async def _seed_user(connection: AsyncConnection) -> UUID:
    user_id = uuid4()
    await connection.execute(
        text(
            "INSERT INTO users (id, email, password_hash, product_id) "
            "VALUES (:id, :email, 'x', 'synthara')"
        ),
        {"id": user_id, "email": f"mig064-{uuid4().hex}@example.com"},
    )
    return user_id


async def test_the_rename_keeps_every_row_and_the_downgrade_drops_only_suno_imports(
    fresh_database_url: str,
) -> None:
    _alembic(fresh_database_url, "upgrade", "063")
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    insert = (
        "INSERT INTO {table} (id, user_id, product_id, kind) VALUES (:id, :user, 'synthara', :kind)"
    )
    try:
        async with engine.begin() as connection:
            user_id = await _seed_user(connection)
            for kind in ("chat_message", "memory_draft", "run"):
                await connection.execute(
                    text(insert.format(table="studio_llm_usage")),
                    {"id": uuid4(), "user": user_id, "kind": kind},
                )

        _alembic(fresh_database_url, "upgrade", "064")
        async with engine.begin() as connection:
            await connection.execute(
                text(insert.format(table="studio_usage")),
                {"id": uuid4(), "user": user_id, "kind": "suno_import"},
            )
            upgraded = {
                row[0] for row in await connection.execute(text("SELECT kind FROM studio_usage"))
            }

        _alembic(fresh_database_url, "downgrade", "063")
        async with engine.connect() as connection:
            downgraded = {
                row[0]
                for row in await connection.execute(text("SELECT kind FROM studio_llm_usage"))
            }
    finally:
        await engine.dispose()

    assert upgraded == {"chat_message", "memory_draft", "run", "suno_import"}
    assert downgraded == {"chat_message", "memory_draft", "run"}


async def _seed_audio(
    connection: AsyncConnection, *, origin: str, provider: str | None, ref: str | None
) -> object:
    """One audio version of a new track, with its upload and hold; returns its id."""
    user_id = await _seed_user(connection)
    ids = {name: uuid4() for name in ("project", "track", "upload", "hold", "audio")}
    ids["user"] = user_id
    statements = [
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
            "INSERT INTO user_images (id, user_id, product_id, storage_key, original_filename, "
            "content_type, size_bytes, format, duration_ms, expires_at) VALUES (:upload, :user, "
            "'synthara', :key, 'a.mp3', 'audio/mpeg', 1, 'mp3', 8000, now() + interval '1 day')"
        ),
        (
            "INSERT INTO library_asset_holds (id, user_id, product_id, upload_id, holder_kind, "
            "holder_id) VALUES (:hold, :user, 'synthara', :upload, 'studio.track_audio', :audio)"
        ),
    ]
    values = {**ids, "key": f"users/{user_id}/uploads/{ids['upload']}.mp3"}
    for statement in statements:
        await connection.execute(text(statement), values)
    await connection.execute(
        text(
            "INSERT INTO studio_track_audio (id, user_id, product_id, track_id, version_number, "
            "origin, hold_id, duration_ms, external_provider, external_ref) VALUES (:audio, "
            ":user, 'synthara', :track, 1, :origin, :hold, 8000, :provider, :ref)"
        ),
        {**ids, "origin": origin, "provider": provider, "ref": ref},
    )
    return ids["audio"]


@pytest.mark.parametrize(
    ("origin", "provider", "ref"),
    [
        ("suno", None, None),
        ("suno", "suno", None),
        ("suno", None, "song-1"),
        ("upload", "suno", "song-1"),
        ("upload", None, "song-1"),
        ("upload", "suno", None),
        ("generated", None, None),
    ],
)
async def test_the_database_refuses_an_audio_origin_without_its_external_reference(
    db_engine: AsyncEngine, origin: str, provider: str | None, ref: str | None
) -> None:
    async with db_engine.connect() as connection:
        transaction = await connection.begin()
        with pytest.raises(IntegrityError):
            await _seed_audio(connection, origin=origin, provider=provider, ref=ref)
        await transaction.rollback()


async def test_the_downgrade_refuses_while_a_suno_audio_version_exists_and_changes_nothing(
    fresh_database_url: str,
) -> None:
    _alembic(fresh_database_url, "upgrade", "064")
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await _seed_audio(connection, origin="upload", provider=None, ref=None)
            imported = await _seed_audio(connection, origin="suno", provider="suno", ref="s-1")

        refused = _run_alembic(fresh_database_url, "downgrade", "063")

        assert refused.returncode != 0
        assert "cannot downgrade to 063: 1 studio audio version(s)" in refused.stderr
        await _assert_upgraded(fresh_database_url)

        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM studio_track_audio WHERE id = :id"), {"id": imported}
            )
        _alembic(fresh_database_url, "downgrade", "063")
        await _assert_downgraded(fresh_database_url)
    finally:
        await engine.dispose()


def test_revision_chain() -> None:
    source = _PATH.read_text()
    assert 'revision: str = "064"' in source
    assert 'down_revision: str | Sequence[str] | None = "063"' in source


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
