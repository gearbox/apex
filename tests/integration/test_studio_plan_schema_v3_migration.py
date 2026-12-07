"""Migration 067: v2 plans become v3, rehashed, and artist tags widen with safe downgrade."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import msgspec
import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text

from src.api.schemas.studio import ArtistCreate
from src.core.enums import StudioDocumentKind as D
from src.core.enums import StudioSectionKind as K
from src.studio.documents import PlanDocument, decode_stored
from src.studio.errors import VersionUnchanged
from src.studio.validation import content_hash, normalize_plan
from tests.studio_support import make_plan, make_section

if TYPE_CHECKING:
    from types import ModuleType
    from uuid import UUID

    from sqlalchemy import Connection

    from tests.studio_world import StudioWorld

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "067_studio_plan_suno_options.py"
)


class _V2Style(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    tags: list[str] = []
    avoid: list[str] = []


class _V2Section(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    id: str
    kind: str
    label: str | None = None
    duration_seconds: int | None = None
    style: _V2Style = _V2Style()
    delivery: list[str] = []
    instrumental: bool = False
    notes: str | None = None


class _V2Plan(msgspec.Struct, kw_only=True, frozen=True, forbid_unknown_fields=True):
    title: str
    idea: str | None = None
    tempo_bpm: int | None = None
    instrumental: bool = False
    global_style: _V2Style = _V2Style()
    references: list[str] = []
    sections: list[_V2Section] = []


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("revision_067", _MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection: Connection, action: str, batch: int | None = None) -> None:
    migration = _load_migration()
    if batch is not None:
        vars(migration)["_BATCH"] = batch
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration, action)()


async def _migrate(w: StudioWorld, action: str, *, batch: int | None = None) -> None:
    await (await w.session.connection()).run_sync(_run, action, batch)


async def _make_v2(w: StudioWorld, version_id: UUID) -> None:
    row = await w.version_row(version_id)
    plan = msgspec.convert(
        {key: value for key, value in row.content.items() if key != "suno"}, _V2Plan
    )
    encoded = msgspec.json.encode(plan)
    digest = hashlib.sha256(b"plan\n\n" + encoded).hexdigest()
    await w.session.execute(
        text(
            "UPDATE studio_document_versions SET content = CAST(:content AS jsonb), "
            "schema_version = 2, content_hash = :digest WHERE id = :id"
        ),
        {"content": encoded.decode(), "digest": digest, "id": version_id},
    )


async def _stored(w: StudioWorld, version_id: UUID) -> tuple[int, dict[str, Any], str]:
    row = (
        await w.session.execute(
            text(
                "SELECT schema_version, content, content_hash "
                "FROM studio_document_versions WHERE id = :id"
            ),
            {"id": version_id},
        )
    ).one()
    return row[0], row[1], row[2]


def test_revision_chain_and_no_application_import() -> None:
    migration = _load_migration()
    assert migration.revision == "067"
    assert migration.down_revision == "066"
    source = _MIGRATION_PATH.read_text()
    assert "from src." not in source
    assert "import src." not in source


def test_alembic_check_has_no_model_drift(test_database_url: str, db_engine: Any) -> None:
    assert db_engine.dialect.name == "postgresql"
    result = subprocess.run(
        ["uv", "run", "--frozen", "alembic", "check"],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "DATABASE_URL": test_database_url},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, f"stdout: {result.stdout}\nstderr: {result.stderr}"


class TestUpgrade:
    async def test_v2_rows_become_v3_with_the_apps_hash_and_still_replay(
        self, enabled_studio: StudioWorld
    ) -> None:
        w = enabled_studio
        track = await w.new_track()
        first_document = make_plan(make_section(K.VERSE), title="First")
        first, _ = await w.plan(track, first_document)
        second_document = make_plan(make_section(K.CHORUS), title="Second", tags=("dream pop",))
        second, _ = await w.plan(track, second_document, parent=first.version.id)
        ids = (first.version.id, second.version.id)
        for version_id in ids:
            await _make_v2(w, version_id)

        await _migrate(w, "upgrade", batch=1)

        for version_id in ids:
            schema_version, content, digest = await _stored(w, version_id)
            assert schema_version == 3
            assert content["suno"] is None
            document = decode_stored(D.PLAN, 3, content)
            assert isinstance(document, PlanDocument)
            assert digest == content_hash(D.PLAN, None, document)

        replay_document = normalize_plan(second_document)
        _, replay_content, replay_digest = await _stored(w, second.version.id)
        assert replay_content == msgspec.json.decode(msgspec.json.encode(replay_document))
        assert replay_digest == content_hash(D.PLAN, None, replay_document)

        replay, created = await w.plan(
            track,
            replay_document,
            parent=first.version.id,
        )
        assert replay.version.id == second.version.id
        assert not created
        with pytest.raises(VersionUnchanged):
            await w.plan(track, first_document, parent=first.version.id)


class TestDowngrade:
    async def test_refuses_a_suno_block_without_changing_rows(
        self, enabled_studio: StudioWorld
    ) -> None:
        from src.studio.documents import SunoPlanOptions

        w = enabled_studio
        track = await w.new_track()
        out, _ = await w.plan(
            track, msgspec.structs.replace(make_plan(), suno=SunoPlanOptions(model="v6"))
        )
        before = await _stored(w, out.version.id)
        with pytest.raises(RuntimeError, match="contain Suno options"):
            await _migrate(w, "downgrade")
        assert await _stored(w, out.version.id) == before

    @pytest.mark.parametrize("overflow", ["tag", "delivery", "artist"])
    async def test_refuses_legacy_item_lengths_without_changing_rows(
        self, enabled_studio: StudioWorld, overflow: str
    ) -> None:
        w = enabled_studio
        entity_id: UUID
        before: object
        if overflow == "artist":
            artist = await w.artists.create(
                w.user_id,
                w.product_id,
                ArtistCreate(name="Long artist", style_tags=["a" * 61]),
            )
            entity_id = artist.id
            before = artist
        else:
            track_id = await w.new_track()
            document = (
                make_plan(title="Long tag", tags=("x" * 61,))
                if overflow == "tag"
                else make_plan(make_section(K.VERSE, delivery=("d" * 41,)), title="Long delivery")
            )
            out, _ = await w.plan(track_id, document)
            entity_id = out.version.id
            before = await _stored(w, out.version.id)

        with pytest.raises(RuntimeError, match="exceed the v2 limits"):
            await _migrate(w, "downgrade")

        if overflow == "artist":
            assert await w.artists.get(entity_id, w.user_id, w.product_id) == before
        else:
            assert await _stored(w, entity_id) == before

    async def test_downgrades_a_representable_v3_plan(self, enabled_studio: StudioWorld) -> None:
        w = enabled_studio
        track = await w.new_track()
        out, _ = await w.plan(track, make_plan(title="Short", tags=("short",)))
        await _migrate(w, "downgrade")
        schema_version, content, digest = await _stored(w, out.version.id)
        assert schema_version == 2
        assert "suno" not in content
        expected = msgspec.json.encode(msgspec.convert(content, _V2Plan))
        assert digest == hashlib.sha256(b"plan\n\n" + expected).hexdigest()
