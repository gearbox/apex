"""Helpers for literal SQL ``LIKE`` substring searches."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.orm.attributes import InstrumentedAttribute
    from sqlalchemy.sql.elements import ColumnElement


def escape_like(term: str) -> str:
    """Escape SQL LIKE metacharacters so a user supplied term is matched literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def ilike_contains(
    column: ColumnElement[Any] | InstrumentedAttribute[Any], term: str
) -> ColumnElement[bool]:
    """Build a case-insensitive substring match with LIKE metacharacters escaped."""
    return column.ilike(f"%{escape_like(term)}%", escape="\\")
