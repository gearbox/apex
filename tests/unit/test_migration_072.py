"""Frozen CHECK text for the Suno cover usage migration."""

from __future__ import annotations

import ast
import re
from pathlib import Path

from src.core.enums import StudioUsageKind

_PATH = (
    Path(__file__).resolve().parents[2]
    / "alembic"
    / "versions"
    / ("072_suno_cover_import_usage.py")
)


def _usage_check(source: ast.Module, function_name: str) -> tuple[str, ...]:
    function = next(
        node
        for node in source.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name
    )
    for node in ast.walk(function):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "create_check_constraint" or len(node.args) < 3:
            continue
        name = node.args[0]
        if isinstance(name, ast.Constant) and name.value == "ck_studio_usage_kind":
            check = node.args[2]
            if isinstance(check, ast.Constant) and isinstance(check.value, str):
                return tuple(re.findall(r"'([^']+)'", check.value))
    raise AssertionError(f"{function_name} has no studio usage CHECK")


def test_upgrade_usage_check_matches_the_enum_exactly() -> None:
    source = ast.parse(_PATH.read_text())
    assert _usage_check(source, "upgrade") == tuple(kind.value for kind in StudioUsageKind)


def test_downgrade_deletes_new_rows_and_restores_the_065_check() -> None:
    source = ast.parse(_PATH.read_text())
    kinds = _usage_check(source, "downgrade")
    assert kinds == tuple(
        kind.value for kind in StudioUsageKind if kind is not StudioUsageKind.SUNO_COVER_IMPORT
    )
    assert "DELETE FROM studio_usage WHERE kind = 'suno_cover_import'" in _PATH.read_text()
