"""What `deploy/restore.sh switch` runs on a restored database before it goes live."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

_SQL = Path(__file__).resolve().parents[2] / "deploy" / "after-restore.sql"


async def test_every_table_with_revocable_credentials_is_cleared(db_session: AsyncSession) -> None:
    """A new table with a ``token_hash`` must be cleared too, or a revoked token works again.

    ``gpu_sessions.callback_token_hash`` is not a user's credential and stays.
    """
    result = await db_session.execute(
        text(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name = 'token_hash'"
        )
    )
    cleared = re.findall(
        r"^DELETE FROM public\.(\w+);$", _SQL.read_text(encoding="utf-8"), re.MULTILINE
    )

    assert sorted(cleared) == sorted(result.scalars().all())
