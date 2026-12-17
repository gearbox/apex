"""Migration 073 (studio final cuts and ``user_images.origin``), its downgrade and backstops."""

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
    StudioFinalCutErrorCode,
    StudioFinalCutStatus,
    UploadOrigin,
    VideoResolution,
)
from tests.integration.test_migration_065 import (
    _alembic,
    _exists,
    _rolled_back,
    _run_alembic,
    fresh_database_url,  # noqa: F401 - pytest fixture
)
from tests.integration.test_migration_068 import _seed_audio

if TYPE_CHECKING:
    from types import ModuleType

    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine


def _revision() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "alembic/versions/073_studio_final_cuts.py"
    spec = importlib.util.spec_from_file_location("revision_073", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_frozen_lists_match_the_enums_of_today() -> None:
    revision = _revision()

    assert set(revision.UPLOAD_ORIGINS) == {origin.value for origin in UploadOrigin}
    assert set(revision.CUT_STATUSES) == {status.value for status in StudioFinalCutStatus}
    assert set(revision.CUT_ERROR_CODES) == {code.value for code in StudioFinalCutErrorCode}
    assert set(revision.CUT_RESOLUTIONS) == {value.value for value in VideoResolution}


_UPLOAD = """INSERT INTO user_images
    (id, user_id, product_id, storage_key, original_filename, content_type, size_bytes, format,
     is_thumbnail, expires_at)
    VALUES (:id, :user, 'synthara', :key, 'a.png', 'image/png', 10, 'png', false,
            now() + interval '1 day')"""

_CUT = """INSERT INTO studio_final_cuts
    (id, user_id, product_id, audio_version_id, storyboard_id, status, error_code, resolution,
     width, height, fps, duration_ms, encoder_version, audio_upload_id, plan, plan_hash,
     price_tokens, lease_token, lease_expires_at, video_upload_id, hold_id)
    VALUES (:cut, :user, 'synthara', :audio, :board, :status, :error_code, :resolution, :width,
            :height, :fps, :duration_ms, 1, :asset, '[]', repeat('p', 64), :price, :lease_token,
            CASE WHEN CAST(:leased AS boolean) THEN now() END, :video, :video_hold)"""


def _cut(ids: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        **ids,
        "cut": uuid4(),
        "status": "queued",
        "error_code": None,
        "resolution": "720p",
        "width": 1280,
        "height": 720,
        "fps": 30,
        "duration_ms": 1000,
        "price": 1,
        "lease_token": None,
        "leased": False,
        "video": None,
        "video_hold": None,
        **changes,
    }


async def _column(connection: AsyncConnection, table: str, column: str) -> bool:
    found = await connection.execute(
        text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :table AND column_name = :column"
        ),
        {"table": table, "column": column},
    )
    return found.first() is not None


async def _constraint_rows(
    connection: AsyncConnection, table: str, kind: str
) -> dict[str, tuple[str, str]]:
    rows = await connection.execute(
        text(
            "SELECT conname, confdeltype::text, pg_get_constraintdef(oid) "
            "FROM pg_constraint WHERE conrelid = to_regclass(:table) AND contype::text = :kind"
        ),
        {"table": table, "kind": kind},
    )
    return {row[0]: (row[1], row[2]) for row in rows}


async def test_up_down_up_and_existing_uploads_read_upload(fresh_database_url: str) -> None:  # noqa: F811
    url = fresh_database_url
    _alembic(url, "upgrade", "072")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            ids = await _seed_audio(connection)
        _alembic(url, "upgrade", "073")
        async with engine.begin() as connection:
            assert await _exists(connection, "studio_final_cuts")
            assert await _exists(connection, "studio_final_cut_requests")
            assert not await _column(connection, "studio_final_cuts", "idempotency_key")
            assert not await _column(connection, "studio_final_cuts", "request_hash")
            origin = await connection.scalar(
                text("SELECT origin FROM user_images WHERE id = :asset"), ids
            )
            assert origin == "upload"
            # A cut and the hold on its video: the downgrade must free the video.
            video, hold = uuid4(), uuid4()
            await connection.execute(
                text(_UPLOAD), {"id": video, "user": ids["user"], "key": f"v-{video}"}
            )
            await connection.execute(
                text(
                    "INSERT INTO library_asset_holds "
                    "(id, user_id, product_id, upload_id, holder_kind, holder_id) "
                    "VALUES (:hold, :user, 'synthara', :video, 'studio.final_cut', :holder)"
                ),
                {"hold": hold, "user": ids["user"], "video": video, "holder": uuid4()},
            )
            await connection.execute(
                text(_CUT), _cut(ids, status="completed", video=video, video_hold=hold)
            )
        _alembic(url, "downgrade", "072")
        async with engine.connect() as connection:
            assert not await _exists(connection, "studio_final_cuts")
            assert not await _column(connection, "user_images", "origin")
            kinds = await connection.execute(text("SELECT holder_kind FROM library_asset_holds"))
            assert sorted(kinds.scalars().all()) == ["studio.track_audio"]
        _alembic(url, "upgrade", "073")
        async with engine.connect() as connection:
            assert await _exists(connection, "studio_final_cuts")
            assert await _exists(connection, "studio_final_cut_requests")
        _alembic(url, "upgrade", "head")
        checked = _run_alembic(url, "check")
        assert checked.returncode == 0, checked.stderr
    finally:
        await engine.dispose()


async def test_migration_073_request_table_has_key_and_cascade_constraints(
    db_engine: AsyncEngine,
) -> None:
    async with _rolled_back(db_engine) as connection:
        assert not await _column(connection, "studio_final_cuts", "idempotency_key")
        assert not await _column(connection, "studio_final_cuts", "request_hash")
        foreign_keys = await _constraint_rows(connection, "studio_final_cut_requests", "f")
        uniques = await _constraint_rows(connection, "studio_final_cut_requests", "u")

        assert uniques["uq_studio_final_cut_requests_user_idempotency"][1].endswith(
            "UNIQUE (user_id, idempotency_key)"
        )
        assert foreign_keys["studio_final_cut_requests_user_id_fkey"][0] == "c"
        assert foreign_keys["studio_final_cut_requests_final_cut_id_fkey"][0] == "c"

        ids = await _seed_audio(connection)
        values = _cut(ids)
        await connection.execute(text(_CUT), values)
        request_id, key = uuid4(), f"request-{uuid4().hex}"
        await connection.execute(
            text(
                "INSERT INTO studio_final_cut_requests "
                "(id, user_id, product_id, idempotency_key, request_hash, final_cut_id) "
                "VALUES (:id, :user, 'synthara', :key, repeat('r', 64), :cut)"
            ),
            {"id": request_id, "user": ids["user"], "key": key, "cut": values["cut"]},
        )
        await connection.execute(text("DELETE FROM studio_final_cuts WHERE id = :cut"), values)
        assert (
            await connection.scalar(
                text("SELECT count(*) FROM studio_final_cut_requests WHERE id = :id"),
                {"id": request_id},
            )
            == 0
        )


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"status": "gone"}, "status"),
        ({"status": "failed", "error_code": "exploded"}, "error_code_value"),
        ({"status": "failed"}, "error_code"),
        ({"error_code": "internal_error"}, "error_code"),
        ({"resolution": "4k"}, "resolution"),
        ({"width": 1279}, "dimensions"),
        ({"height": 0}, "dimensions"),
        ({"fps": 24}, "fps"),
        ({"duration_ms": 0}, "duration"),
        ({"price": -1}, "price"),
        ({"status": "running"}, "lease"),
        ({"leased": True}, "lease"),
        ({"status": "completed"}, "result"),
    ],
)
async def test_cut_checks(db_engine: AsyncEngine, changes: dict[str, Any], constraint: str) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        with pytest.raises(IntegrityError, match=f"ck_studio_final_cuts_{constraint}"):
            await connection.execute(text(_CUT), _cut(ids, **changes))


async def test_an_upload_has_a_known_origin(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        with pytest.raises(IntegrityError, match="ck_user_images_origin"):
            await connection.execute(text("UPDATE user_images SET origin = 'elsewhere'"), ids)


async def test_the_audio_cascade_removes_cuts_and_the_storyboard_delete_keeps_them(
    db_engine: AsyncEngine,
) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        values = _cut(ids)
        await connection.execute(text(_CUT), values)
        await connection.execute(text("DELETE FROM studio_storyboards WHERE id = :board"), ids)
        kept = await connection.execute(
            text("SELECT storyboard_id FROM studio_final_cuts WHERE id = :cut"), values
        )
        assert [row[0] for row in kept.all()] == [None]
        await connection.execute(text("DELETE FROM studio_track_audio WHERE id = :audio"), ids)
        assert await connection.scalar(text("SELECT count(*) FROM studio_final_cuts")) == 0


async def test_a_held_video_of_a_cut_cannot_be_deleted(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        ids = await _seed_audio(connection)
        video, hold = uuid4(), uuid4()
        await connection.execute(
            text(_UPLOAD), {"id": video, "user": ids["user"], "key": f"v-{video}"}
        )
        await connection.execute(
            text(
                "INSERT INTO library_asset_holds "
                "(id, user_id, product_id, upload_id, holder_kind, holder_id) "
                "VALUES (:hold, :user, 'synthara', :video, 'studio.final_cut', :holder)"
            ),
            {"hold": hold, "user": ids["user"], "video": video, "holder": uuid4()},
        )
        await connection.execute(
            text(_CUT), _cut(ids, status="completed", video=video, video_hold=hold)
        )
        async with connection.begin_nested() as savepoint:
            with pytest.raises(IntegrityError, match="fk_studio_final_cuts_hold"):
                await connection.execute(
                    text("DELETE FROM library_asset_holds WHERE id = :hold"), {"hold": hold}
                )
            await savepoint.rollback()
