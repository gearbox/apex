"""An MCP catalog session is read-only at the PostgreSQL transaction level."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.api.dependencies.mcp import get_studio_catalog_service

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def test_catalog_provider_sets_transaction_read_only(db_session: AsyncSession) -> None:
    await db_session.commit()
    await get_studio_catalog_service(db_session)

    with pytest.raises(DBAPIError) as captured:
        await db_session.execute(
            text(
                "INSERT INTO studio_artists (id, user_id, product_id, name) "
                "VALUES (:id, :user_id, 'synthara', 'never written')"
            ),
            {"id": uuid4(), "user_id": uuid4()},
        )

    assert getattr(captured.value.orig, "sqlstate", None) == "25006"
    await db_session.rollback()
