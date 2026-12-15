"""Frozen CHECK text for the Suno cover usage migration."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.unit._alembic_ast import _usage_check

_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / ("072_suno_cover_import_usage.py")
)


def test_upgrade_usage_check_is_frozen_to_072() -> None:
    source = ast.parse(_PATH.read_text())
    assert _usage_check(source, "upgrade") == (
        "chat_message",
        "memory_draft",
        "run",
        "suno_import",
        "suno_generation",
        "suno_cover_import",
    )


def test_downgrade_deletes_new_rows_and_restores_the_065_check() -> None:
    source = ast.parse(_PATH.read_text())
    kinds = _usage_check(source, "downgrade")
    assert kinds == (
        "chat_message",
        "memory_draft",
        "run",
        "suno_import",
        "suno_generation",
    )
    assert "DELETE FROM studio_usage WHERE kind = 'suno_cover_import'" in _PATH.read_text()
