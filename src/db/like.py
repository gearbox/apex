"""Helpers for literal SQL ``LIKE`` substring searches."""

from __future__ import annotations


def escape_like(term: str) -> str:
    """Escape SQL LIKE metacharacters so a user supplied term is matched literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
