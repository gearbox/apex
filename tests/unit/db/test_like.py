"""Tests for literal SQL LIKE matching helpers."""

from __future__ import annotations

import pytest
from sqlalchemy import column

from src.db.like import ilike_contains


@pytest.mark.parametrize(
    ("term", "expected_pattern"),
    (("%", r"%\%%"), ("_", r"%\_%"), ("\\", r"%\\%")),
)
def test_ilike_contains_escapes_like_metacharacters(term: str, expected_pattern: str) -> None:
    expression = ilike_contains(column("value"), term)

    assert expression.right.value == expected_pattern
    assert expression.modifiers["escape"] == "\\"
