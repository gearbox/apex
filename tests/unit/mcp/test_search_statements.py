"""The Studio catalog search SQL stays aligned with its common row shape."""

from __future__ import annotations

from dataclasses import fields
from types import MappingProxyType
from typing import get_args
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.enums import SearchKind
from src.db.repositories.studio_search import (
    _KIND_QUERIES,
    SearchRow,
    StudioSearchRepository,
)


def test_every_kind_selects_search_row_fields() -> None:
    field_names = {field.name for field in fields(SearchRow)}
    user_id = uuid4()

    for builder in _KIND_QUERIES.values():
        statement = builder("needle", user_id, "vex")
        selected = set(statement.selected_columns.keys())

        assert selected <= field_names
        assert {"id", "title", "matched_text"} <= selected


async def test_unknown_kind_is_a_value_error() -> None:
    repository = StudioSearchRepository(AsyncMock(spec=AsyncSession))

    with pytest.raises(ValueError, match="Unsupported search kind: 'unknown'"):
        await repository.search(
            "unknown",  # type: ignore[arg-type]
            "needle",
            user_id=uuid4(),
            product_id="vex",
            limit=1,
        )


def test_every_kind_has_a_query() -> None:
    assert set(_KIND_QUERIES) == set(get_args(SearchKind))
    assert type(_KIND_QUERIES) is MappingProxyType
