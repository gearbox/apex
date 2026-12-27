"""Migration 076 (sign-up bonus): round trip, seed and constraints."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.core.enums import SignupBonusStatus
from src.core.product_registry import SYNTHARA_CONFIG
from tests.integration.test_migration_065 import (
    _alembic,
    _exists,
    _rolled_back,
    _run_alembic,
    fresh_database_url,  # noqa: F401 - pytest fixture
)
from tests.integration.test_migration_073 import _constraint_rows

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

_USER = """INSERT INTO users (id, email, product_id, is_active, email_verified_at)
    VALUES (gen_random_uuid(), 'old@example.com', 'synthara', true, now()) RETURNING id"""
_BONUS = """INSERT INTO signup_bonuses
    (id, user_id, product_id, inbox_key, tokens, status, created_at, granted_at)
    VALUES (gen_random_uuid(), :user, 'synthara', 'k', :tokens, :status, now(), {granted_at})"""


_SUBSCRIBERS = """SELECT user_id FROM admin_notification_preferences
    WHERE notification_class = 'signup_bonus.held'"""


async def test_linked_admins_are_subscribed_to_the_alert(
    fresh_database_url: str,  # noqa: F811
) -> None:
    url = fresh_database_url
    _alembic(url, "upgrade", "075")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            admin = await connection.scalar(text(_USER))
            await connection.execute(
                text(
                    "INSERT INTO admin_telegram_links (id, user_id, product_id, chat_id)"
                    " VALUES (gen_random_uuid(), :user, 'synthara', 555)"
                ),
                {"user": admin},
            )

        _alembic(url, "upgrade", "076")
        async with engine.connect() as connection:
            assert (await connection.scalars(text(_SUBSCRIBERS))).all() == [admin]

        _alembic(url, "downgrade", "075")
        async with engine.connect() as connection:
            assert (await connection.scalars(text(_SUBSCRIBERS))).all() == []
    finally:
        await engine.dispose()


async def test_up_down_up_seeds_synthara_only_and_check_is_clean(
    fresh_database_url: str,  # noqa: F811
) -> None:
    url = fresh_database_url
    _alembic(url, "upgrade", "076")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            seed = await connection.execute(
                text("SELECT product_id, tokens, daily_limit FROM signup_bonus_settings")
            )
            assert [tuple(row) for row in seed] == [(SYNTHARA_CONFIG.slug, 300, 100)]

        _alembic(url, "downgrade", "075")
        async with engine.connect() as connection:
            assert not await _exists(connection, "signup_bonuses")
            assert not await _exists(connection, "signup_bonus_settings")

        _alembic(url, "upgrade", "head")
        checked = _run_alembic(url, "check")
        assert checked.returncode == 0, checked.stderr
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    ("tokens", "status", "granted_at", "constraint"),
    [
        (0, "granted", "now()", "ck_signup_bonuses_tokens"),
        (300, "lost", "NULL", "ck_signup_bonuses_status"),
        (300, "held", "now()", "ck_signup_bonuses_granted_at"),
        (300, "granted", "NULL", "ck_signup_bonuses_granted_at"),
    ],
)
async def test_the_database_refuses_an_impossible_bonus(
    db_engine: AsyncEngine, tokens: int, status: str, granted_at: str, constraint: str
) -> None:
    async with _rolled_back(db_engine) as connection:
        user = await connection.scalar(text(_USER))
        statement = text(_BONUS.format(granted_at=granted_at))
        with pytest.raises(IntegrityError, match=constraint):
            await connection.execute(statement, {"user": user, "tokens": tokens, "status": status})


async def test_a_deleted_user_takes_the_bonus_along(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        foreign_keys = await _constraint_rows(connection, "signup_bonuses", "f")
        actions = {name: action for name, (action, _definition) in foreign_keys.items()}
        assert actions == {"fk_signup_bonuses_user_id_users": "c"}

        settings_keys = await _constraint_rows(connection, "signup_bonus_settings", "f")
        assert [action for action, _definition in settings_keys.values()] == ["n"]


async def test_the_status_check_matches_the_enum(db_engine: AsyncEngine) -> None:
    async with _rolled_back(db_engine) as connection:
        checks = await _constraint_rows(connection, "signup_bonuses", "c")
    _action, definition = checks["ck_signup_bonuses_status"]
    assert all(f"'{status.value}'" in definition for status in SignupBonusStatus)
    assert definition.count("::character varying") == len(SignupBonusStatus)
