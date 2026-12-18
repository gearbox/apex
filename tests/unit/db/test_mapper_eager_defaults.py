"""Database mapper invariants for server-generated update values."""

from __future__ import annotations

from sqlalchemy.sql.elements import ClauseElement

import src.db.models as models


def test_mappers_with_sql_expression_onupdate_fetch_server_defaults() -> None:
    """SQL-expression onupdate values must be available without async lazy loads."""
    missing_defaults = [
        f"{mapper.class_.__name__}.{column.key}"
        for mapper in models.Base.registry.mappers
        for column in mapper.columns
        if column.onupdate is not None
        and isinstance(column.onupdate.arg, ClauseElement)
        and mapper.eager_defaults is not True
    ]

    assert missing_defaults == []
