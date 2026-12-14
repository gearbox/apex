"""Migration 070: model parity, same-track keys, and reversible table creation."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING, cast

from alembic.autogenerate import compare_metadata
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text

from src.db.models import Base
from src.db.models.studio import StudioTrackRelease

if TYPE_CHECKING:
    from types import ModuleType

    from sqlalchemy import Connection, Table
    from sqlalchemy.ext.asyncio import AsyncEngine

_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "070_studio_track_releases.py"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("revision_070", _PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection: Connection, action: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), action)()


def _drift(connection: Connection) -> list[str]:
    diffs = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    return [
        str(item)
        for diff in diffs
        for item in (diff if isinstance(diff, list) else [diff])
        if "studio_track_releases" in repr(item)
    ]


async def test_revision_070_model_parity_and_downgrade(
    db_engine: AsyncEngine,
) -> None:
    migration = _load()
    assert migration.revision == "070"
    assert migration.down_revision == "069"
    release_table = cast("Table", StudioTrackRelease.__table__)
    assert {constraint.name for constraint in release_table.constraints} >= {
        "fk_studio_track_releases_track_owner",
        "fk_studio_track_releases_audio_version",
        "ck_studio_track_releases_destination",
        "ck_studio_track_releases_offline_url",
        "ck_studio_track_releases_online_url",
        "ck_studio_track_releases_label_required",
    }
    tree = ast.parse(_PATH.read_text())
    imported = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    assert not any(name == "src" or name.startswith("src.") for name in imported)

    async with db_engine.connect() as connection:
        transaction = await connection.begin()
        await connection.run_sync(_run, "downgrade")
        assert not (
            await connection.execute(
                text("SELECT to_regclass('studio_track_releases') IS NOT NULL")
            )
        ).scalar_one()
        await connection.run_sync(_run, "upgrade")
        constraints = (
            await connection.execute(
                text(
                    "SELECT conname, confdeltype::text FROM pg_constraint "
                    "WHERE conrelid = 'studio_track_releases'::regclass"
                )
            )
        ).all()
        by_name = dict(constraints)
        assert by_name["fk_studio_track_releases_track_owner"] == "c"
        assert by_name["fk_studio_track_releases_audio_version"] == "a"
        assert await connection.run_sync(_drift) == []
        await transaction.rollback()
