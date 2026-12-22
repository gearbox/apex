"""Migration 055: upgrade / downgrade / upgrade, and the constraints the design depends on."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import text

if TYPE_CHECKING:
    from types import ModuleType

    from sqlalchemy import Connection
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

_MIGRATION_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "055_studio_foundation.py"
)
_MIGRATION_057_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "057_studio_runs.py"
)
_MIGRATION_058_PATH = _MIGRATION_057_PATH.with_name("058_studio_run_inputs.py")
_MIGRATION_059_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "059_studio_artist_memories.py"
)
_MIGRATION_060_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "060_studio_artist_chat.py"
)
_MIGRATION_061_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "061_studio_cast_asset_holds.py"
)
_MIGRATION_062_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "062_studio_track_audio.py"
)
_MIGRATION_063_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "063_studio_audio_timelines.py"
)
_MIGRATION_064_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "064_suno_link.py"
)
_MIGRATION_065_PATH = (
    Path(__file__).resolve().parents[2] / "alembic" / "versions" / "065_suno_generation.py"
)
_MIGRATION_066_PATH = _MIGRATION_065_PATH.with_name("066_studio_storyboards.py")
_MIGRATION_067_PATH = _MIGRATION_065_PATH.with_name("067_studio_plan_suno_options.py")
_MIGRATION_068_PATH = _MIGRATION_065_PATH.with_name("068_studio_shot_takes.py")
_MIGRATION_069_PATH = _MIGRATION_065_PATH.with_name("069_mcp_oauth.py")
_MIGRATION_070_PATH = _MIGRATION_065_PATH.with_name("070_studio_track_releases.py")
_MIGRATION_071_PATH = _MIGRATION_065_PATH.with_name("071_studio_release_kit.py")
_MIGRATION_072_PATH = _MIGRATION_065_PATH.with_name("072_suno_cover_import_usage.py")
_MIGRATION_073_PATH = _MIGRATION_065_PATH.with_name("073_studio_final_cuts.py")
_MIGRATION_075_PATH = _MIGRATION_065_PATH.with_name("075_audio_analysis_jobs.py")
_TABLES = (
    "studio_artists",
    "studio_project_profiles",
    "studio_tracks",
    "studio_document_versions",
    "studio_runs",  # added by 057; it references the tracks, so 055 cannot be undone without it
    "studio_artist_memories",  # added by 059; it references the artists, same reason
    # added by 060; the chats reference the artists, the messages the chats, the drafts both
    "studio_artist_chats",
    "studio_artist_chat_messages",
    "studio_memory_drafts",
    "studio_usage",  # also added by 060: the hourly-limit ledger (its only FK is to users)
    # added by 061 (with library_asset_holds, which is not a studio_ table): the artists carry an
    # FK to the cast members, so 061 must be undone before 055's artists can be
    "studio_cast_members",
    "studio_cast_references",
    "studio_cast_looks",
    "studio_cast_look_references",
    # added by 062: the audio versions reference the tracks, so 055 cannot be undone without it
    "studio_track_audio",
    # added by 063: the timelines reference the audio versions and the tracks
    "studio_audio_timelines",
    # added by 065: the generations and their songs reference the tracks (and the artists gain a
    # column)
    "studio_suno_generations",
    "studio_suno_songs",
    "studio_storyboards",  # added by 066, referencing the audio versions and timelines
    "studio_take_requests",  # added by 068, request-level render idempotency records
    "studio_shot_takes",  # added by 068, referencing the audio versions and the storyboards
    "studio_shot_picks",  # also 068: the picks reference the takes and the holds
    "studio_final_cuts",  # added by 073, references the audio versions, storyboards and holds
    "studio_final_cut_requests",  # added by 073, request-level final-cut idempotency records
    "studio_track_releases",  # added by 070, references the tracks and their audio versions
)


def _load_migration(path: Path = _MIGRATION_PATH, name: str = "revision_055") -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection: Connection, action: str, *, revision: str = "055") -> None:
    migration = {
        "055": _load_migration,
        "057": lambda: _load_migration(_MIGRATION_057_PATH, "revision_057"),
        "058": lambda: _load_migration(_MIGRATION_058_PATH, "revision_058"),
        "059": lambda: _load_migration(_MIGRATION_059_PATH, "revision_059"),
        "060": lambda: _load_migration(_MIGRATION_060_PATH, "revision_060"),
        "061": lambda: _load_migration(_MIGRATION_061_PATH, "revision_061"),
        "062": lambda: _load_migration(_MIGRATION_062_PATH, "revision_062"),
        "063": lambda: _load_migration(_MIGRATION_063_PATH, "revision_063"),
        "064": lambda: _load_migration(_MIGRATION_064_PATH, "revision_064"),
        "065": lambda: _load_migration(_MIGRATION_065_PATH, "revision_065"),
        "066": lambda: _load_migration(_MIGRATION_066_PATH, "revision_066"),
        "067": lambda: _load_migration(_MIGRATION_067_PATH, "revision_067"),
        "068": lambda: _load_migration(_MIGRATION_068_PATH, "revision_068"),
        "069": lambda: _load_migration(_MIGRATION_069_PATH, "revision_069"),
        "070": lambda: _load_migration(_MIGRATION_070_PATH, "revision_070"),
        "071": lambda: _load_migration(_MIGRATION_071_PATH, "revision_071"),
        "072": lambda: _load_migration(_MIGRATION_072_PATH, "revision_072"),
        "073": lambda: _load_migration(_MIGRATION_073_PATH, "revision_073"),
        "075": lambda: _load_migration(_MIGRATION_075_PATH, "revision_075"),
    }[revision]()
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration, action)()


async def _tables(connection: AsyncConnection) -> set[str]:
    rows = await connection.execute(
        text("SELECT tablename FROM pg_tables WHERE tablename LIKE 'studio\\_%'")
    )
    return {row[0] for row in rows}


async def _constraints(connection: AsyncConnection) -> dict[str, tuple[str, str, str]]:
    """name -> (type, definition, delete-action) for every studio constraint."""
    rows = await connection.execute(
        text(
            "SELECT conname, contype::text, pg_get_constraintdef(oid), confdeltype::text "
            "FROM pg_constraint WHERE conrelid::regclass::text LIKE 'studio\\_%'"
        )
    )
    return {row[0]: (row[1], row[2], row[3]) for row in rows}


def test_revision_chain() -> None:
    migration = _load_migration()
    assert migration.revision == "055"
    assert migration.down_revision == "054"


async def test_upgrade_downgrade_upgrade_round_trip(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as connection:
        transaction = await connection.begin()
        assert await _tables(connection) == set(_TABLES)
        usage_check = (await _constraints(connection))["ck_studio_usage_kind"][1]
        assert "'suno_cover_import'" in usage_check

        # newest first: 075's analysis jobs reference the audio versions and the analyses (and add
        # a column to the audio versions); 073's cuts reference audio, storyboards and holds;
        # 071's artwork pointers
        # reference holds, 070's releases reference tracks and audio,
        # 066's storyboards sit on the audio and timeline tables,
        # 065's Suno generations sit on 055's tracks and on 062's unique key over
        # them, 064 renames 060's ledger, 063's timelines sit on 062's audio versions,
        # whose table and columns sit on
        # 055's tracks (and on 061's holds), 061's
        # column and FK sit on 055's artists, 060's tables reference 055's artists (and 059's
        # unique key on them), 059's table references 055's artists, 057's references 055's tracks
        await connection.run_sync(_run, "downgrade", revision="075")
        await connection.run_sync(_run, "downgrade", revision="073")
        await connection.run_sync(_run, "downgrade", revision="072")
        downgraded_usage_check = (await _constraints(connection))["ck_studio_usage_kind"][1]
        assert "'suno_cover_import'" not in downgraded_usage_check
        await connection.run_sync(_run, "downgrade", revision="071")
        await connection.run_sync(_run, "downgrade", revision="070")
        await connection.run_sync(_run, "downgrade", revision="069")
        await connection.run_sync(_run, "downgrade", revision="068")
        await connection.run_sync(_run, "downgrade", revision="067")
        await connection.run_sync(_run, "downgrade", revision="066")
        await connection.run_sync(_run, "downgrade", revision="065")
        await connection.run_sync(_run, "downgrade", revision="064")
        await connection.run_sync(_run, "downgrade", revision="063")
        await connection.run_sync(_run, "downgrade", revision="062")
        await connection.run_sync(_run, "downgrade", revision="061")
        await connection.run_sync(_run, "downgrade", revision="060")
        await connection.run_sync(_run, "downgrade", revision="059")
        await connection.run_sync(_run, "downgrade", revision="058")
        await connection.run_sync(_run, "downgrade", revision="057")
        await connection.run_sync(_run, "downgrade")
        assert await _tables(connection) == set()

        await connection.run_sync(_run, "upgrade")
        await connection.run_sync(_run, "upgrade", revision="057")
        await connection.run_sync(_run, "upgrade", revision="058")
        await connection.run_sync(_run, "upgrade", revision="059")
        await connection.run_sync(_run, "upgrade", revision="060")
        await connection.run_sync(_run, "upgrade", revision="061")
        await connection.run_sync(_run, "upgrade", revision="062")
        await connection.run_sync(_run, "upgrade", revision="063")
        await connection.run_sync(_run, "upgrade", revision="064")
        await connection.run_sync(_run, "upgrade", revision="065")
        await connection.run_sync(_run, "upgrade", revision="066")
        await connection.run_sync(_run, "upgrade", revision="067")
        await connection.run_sync(_run, "upgrade", revision="068")
        await connection.run_sync(_run, "upgrade", revision="069")
        await connection.run_sync(_run, "upgrade", revision="070")
        await connection.run_sync(_run, "upgrade", revision="071")
        await connection.run_sync(_run, "upgrade", revision="072")
        await connection.run_sync(_run, "upgrade", revision="073")
        await connection.run_sync(_run, "upgrade", revision="075")
        upgraded_usage_check = (await _constraints(connection))["ck_studio_usage_kind"][1]
        assert "'suno_cover_import'" in upgraded_usage_check
        assert await _tables(connection) == set(_TABLES)
        await transaction.rollback()


async def test_constraints_and_indexes_match_the_design(db_engine: AsyncEngine) -> None:
    async with db_engine.connect() as connection:
        constraints = await _constraints(connection)

        # deferrable unique for position swaps
        _, definition, _ = constraints["uq_studio_tracks_project_position"]
        assert "DEFERRABLE INITIALLY DEFERRED" in definition

        # idempotency key: NULL parents must collide
        nulls_not_distinct = (
            await connection.execute(
                text(
                    "SELECT i.indnullsnotdistinct FROM pg_index i "
                    "JOIN pg_class c ON c.oid = i.indexrelid "
                    "WHERE c.relname = 'uq_studio_doc_versions_sibling_content'"
                )
            )
        ).scalar_one()
        assert nulls_not_distinct is True

        # same-track integrity is composite
        for name, columns in {
            "fk_studio_doc_versions_parent": ("parent_version_id", "track_id", "kind"),
            "fk_studio_doc_versions_based_on_plan": ("based_on_plan_version_id", "track_id"),
            "fk_studio_tracks_current_plan_version": ("current_plan_version_id", "id"),
            "fk_studio_tracks_current_lyrics_version": ("current_lyrics_version_id", "id"),
        }.items():
            kind, definition, action = constraints[name]
            assert kind == "f"
            assert definition.startswith(f"FOREIGN KEY ({', '.join(columns)})"), definition
            assert action == "a"  # NO ACTION

        # ... and its targets exist
        assert "UNIQUE (id, track_id)" in constraints["uq_studio_doc_versions_id_track"][1]
        assert (
            "UNIQUE (id, track_id, kind)" in constraints["uq_studio_doc_versions_id_track_kind"][1]
        )
        assert (
            "UNIQUE (track_id, kind, version_number)"
            in constraints["uq_studio_doc_versions_number"][1]
        )

        # NO ACTION (not RESTRICT / CASCADE) on the backstops
        by_definition = {d: a for _, d, a in constraints.values()}
        assert by_definition["FOREIGN KEY (artist_id) REFERENCES studio_artists(id)"] == "a"
        assert (
            by_definition[
                "FOREIGN KEY (library_project_id) REFERENCES studio_project_profiles(library_project_id)"
            ]
            == "a"
        )
        # cascades
        assert (
            by_definition[
                "FOREIGN KEY (library_project_id) REFERENCES library_projects(id) ON DELETE CASCADE"
            ]
            == "c"
        )
        assert (
            by_definition["FOREIGN KEY (track_id) REFERENCES studio_tracks(id) ON DELETE CASCADE"]
            == "c"
        )

        for check in (
            "ck_studio_project_profiles_release_kind",
            "ck_studio_tracks_position",
            "ck_studio_tracks_lyrics_need_plan",
            "ck_studio_doc_versions_kind",
            "ck_studio_doc_versions_origin",
            "ck_studio_doc_versions_number",
            "ck_studio_doc_versions_schema_version",
            "ck_studio_doc_versions_based_on_iff_lyrics",
        ):
            assert constraints[check][0] == "c"


async def test_check_values_are_generated_from_the_enums(db_engine: AsyncEngine) -> None:
    from src.core.enums import StudioDocumentKind, StudioDocumentOrigin, StudioReleaseKind

    async with db_engine.connect() as connection:
        constraints = await _constraints(connection)
    for name, enum in (
        ("ck_studio_project_profiles_release_kind", StudioReleaseKind),
        ("ck_studio_doc_versions_kind", StudioDocumentKind),
        ("ck_studio_doc_versions_origin", StudioDocumentOrigin),
    ):
        definition = constraints[name][1]
        for member in enum:
            assert f"'{member.value}'" in definition, (name, member)


@pytest.mark.parametrize(
    "index",
    [
        "uq_studio_artists_owner_name",
        "ix_studio_artists_product_id",
        "ix_studio_project_profiles_artist_id",
        "ix_studio_project_profiles_product_id",
        "ix_studio_tracks_product_id",
        "ix_studio_tracks_user_id",
        "ix_studio_document_versions_product_id",
        "ix_studio_document_versions_user_id",
        "ix_studio_doc_versions_based_on",
        "ix_studio_doc_versions_list",
    ],
)
async def test_indexes_exist(db_engine: AsyncEngine, index: str) -> None:
    async with db_engine.connect() as connection:
        found = (
            await connection.execute(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = :n"), {"n": index}
            )
        ).scalar_one_or_none()
    assert found is not None
    if index == "uq_studio_artists_owner_name":
        assert "lower((name)::text)" in found
        assert "UNIQUE" in found
    if index == "ix_studio_doc_versions_list":
        assert "created_at DESC, id DESC" in found
    if index.endswith("_user_id"):  # the users ON DELETE CASCADE must not scan sequentially
        assert found.endswith("USING btree (user_id)")
