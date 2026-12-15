"""The newest usage CHECK migration must keep pace with the runtime enum."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from src.core.enums import StudioUsageKind
from tests.unit._alembic_ast import _usage_check

_ROOT = Path(__file__).resolve().parents[2]
_VERSIONS = _ROOT / "alembic" / "versions"


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        (
            "064_suno_link.py",
            ("chat_message", "memory_draft", "run", "suno_import"),
        ),
        (
            "065_suno_generation.py",
            ("chat_message", "memory_draft", "run", "suno_import", "suno_generation"),
        ),
        (
            "072_suno_cover_import_usage.py",
            (
                "chat_message",
                "memory_draft",
                "run",
                "suno_import",
                "suno_generation",
                "suno_cover_import",
            ),
        ),
    ],
    ids=["064", "065", "072"],
)
def test_usage_check_parser_reads_frozen_migration_history(
    filename: str, expected: tuple[str, ...]
) -> None:
    source = ast.parse((_VERSIONS / filename).read_text())

    assert _usage_check(source, "upgrade") == expected


def test_usage_check_parser_accepts_keyword_condition() -> None:
    source = ast.parse(
        """\
def upgrade():
    op.create_check_constraint(
        "ck_studio_usage_kind", "studio_usage",
        condition="kind IN ('chat_message', 'run')",
    )
"""
    )

    assert _usage_check(source, "upgrade") == ("chat_message", "run")


def test_the_newest_usage_check_matches_the_enum() -> None:
    candidates: list[tuple[int, tuple[str, ...]]] = []
    for path in _VERSIONS.glob("*.py"):
        prefix = re.match(r"(\d+)_", path.name)
        if prefix is None:
            continue
        source = ast.parse(path.read_text())
        try:
            kinds = _usage_check(source, "upgrade")
        except AssertionError:
            continue
        candidates.append((int(prefix.group(1)), kinds))

    assert candidates, "no migration defines ck_studio_usage_kind"
    newest_revision, kinds = max(candidates, key=lambda candidate: candidate[0])
    expected = tuple(kind.value for kind in StudioUsageKind)

    assert newest_revision > 0
    assert len(kinds) == len(expected)
    assert set(kinds) == set(expected)
