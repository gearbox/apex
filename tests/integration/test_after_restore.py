"""What `deploy/restore.sh switch` runs on a restored database before it goes live.

A backup brings back every credential that was revoked after it was taken. These tests fail when
the app learns a new kind of credential and `deploy/after-restore.sql` doesn't.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import event, text

from src.api.services.token_revocation import TokenRevocationService
from src.db.repositories.user import UserRepository
from tests.revocation_support import make_session_termination

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from tests.integration.conftest import UserFactory

_SQL = Path(__file__).resolve().parents[2] / "deploy" / "after-restore.sql"


def _cleared() -> set[str]:
    return set(
        re.findall(r"^DELETE FROM public\.(\w+);$", _SQL.read_text(encoding="utf-8"), re.MULTILINE)
    )


async def test_every_table_with_a_token_hash_is_cleared(db_session: AsyncSession) -> None:
    """``gpu_sessions.callback_token_hash`` is not a user's credential and stays."""
    result = await db_session.execute(
        text(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name = 'token_hash'"
        )
    )
    tables = set(result.scalars())

    assert tables
    assert tables <= _cleared()


async def test_everything_that_ending_a_users_sessions_changes_is_cleared(
    db_session: AsyncSession, make_user: UserFactory
) -> None:
    user = await make_user()
    changed: set[str] = set()

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        changed.update(re.findall(r"^\s*(?:UPDATE|DELETE FROM|INSERT INTO) (\w+)", statement))

    connection = (await db_session.connection()).sync_connection
    event.listen(connection, "before_cursor_execute", record)
    try:
        await make_session_termination(
            user_repo=UserRepository(db_session),
            token_revocation=TokenRevocationService(None, max_token_ttl_seconds=0),
            session=db_session,
        ).terminate_all(user.id, op="test", source="test")
    finally:
        event.remove(connection, "before_cursor_execute", record)

    assert {"refresh_tokens", "mcp_oauth_grants", "push_subscriptions"} <= changed
    assert changed <= _cleared()
