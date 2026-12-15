"""AST helpers for assertions about literal schema history in Alembic migrations."""

from __future__ import annotations

import ast
import re


def _usage_check(source: ast.Module, function_name: str) -> tuple[str, ...]:
    """Read a migration function's literal ``ck_studio_usage_kind`` CHECK values."""
    function = next(
        node
        for node in source.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function_name
    )
    for node in ast.walk(function):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "create_check_constraint":
            continue

        name_node = _argument(node, "name", 0)
        condition_node = _argument(node, "condition", 2)
        if name_node is None or condition_node is None:
            continue
        if _literal_string(name_node) != "ck_studio_usage_kind":
            continue
        condition = _literal_string(condition_node)
        if condition is not None:
            return tuple(re.findall(r"'([^']+)'", condition))

    raise AssertionError(f"{function_name} has no studio usage CHECK")


def _argument(call: ast.Call, name: str, position: int) -> ast.expr | None:
    if len(call.args) > position:
        return call.args[position]
    return next((keyword.value for keyword in call.keywords if keyword.arg == name), None)


def _literal_string(node: ast.expr) -> str | None:
    try:
        value = ast.literal_eval(node)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, str) else None
