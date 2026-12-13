"""Shared keyset ordering helpers for newest-first repository pages."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import literal, tuple_

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from sqlalchemy.orm import InstrumentedAttribute
    from sqlalchemy.sql import Select


def newest_first_page[*Ts](
    query: Select[*Ts],
    created_at: InstrumentedAttribute[datetime],
    id_: InstrumentedAttribute[UUID],
    cursor_ts: datetime | None,
    cursor_id: UUID | None,
    limit: int,
) -> Select[*Ts]:
    """Return a newest-first keyset page, fetching one extra row to detect another page."""
    if cursor_ts is not None and cursor_id is not None:
        query = query.where(
            tuple_(created_at, id_) < tuple_(literal(cursor_ts), literal(cursor_id))
        )
    return query.order_by(created_at.desc(), id_.desc()).limit(limit + 1)
