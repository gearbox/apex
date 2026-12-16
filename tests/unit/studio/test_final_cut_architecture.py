"""The rules of the final cut that its code must keep, as durable checks (S4c)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "src"
PACKAGE = sorted((SRC / "api/services/studio_final_cuts").glob("*.py"))
CORE = SRC / "studio/final_cut.py"
REPOSITORY = SRC / "db/repositories/studio_final_cuts.py"
WORKER = SRC / "workers/studio_final_cut.py"


def _imported(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def _names(path: Path) -> set[str]:
    """Every name and attribute the code of ``path`` spells (docstrings and comments excluded)."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
    return found


def _strings(path: Path) -> list[str]:
    """The string literals of the code, docstrings left out."""
    tree = ast.parse(path.read_text())
    docstrings = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def test_the_package_is_not_empty() -> None:
    assert {path.name for path in PACKAGE} >= {
        "__init__.py",
        "assembler.py",
        "encoder.py",
        "events.py",
        "request.py",
        "views.py",
    }


def test_the_pure_core_imports_nothing_of_the_outside() -> None:
    for module in _imported(CORE):
        assert not module.startswith(("src.api", "src.db", "src.integrations", "src.workers")), (
            module
        )


def test_only_the_encoder_builds_ffmpeg_arguments() -> None:
    builders = {
        path.name
        for path in [*PACKAGE, CORE, REPOSITORY, WORKER]
        if any(value in {"libx264", "-i", "-vf", "-c:v"} for value in _strings(path))
    }
    assert builders == {"encoder.py"}


def test_a_cut_is_no_generation_job() -> None:
    """No provider, no ``GenerationJob``: a cut is made here, from files already paid for."""
    for path in [*PACKAGE, CORE]:
        assert not {"GenerationJob", "GenerationService", "Provider"} & _names(path), path
        assert not any(m.startswith("src.api.services.generation") for m in _imported(path)), path


def test_the_repository_never_commits_and_nothing_asserts() -> None:
    assert not re.search(r"session\.(commit|flush|rollback)\(", REPOSITORY.read_text())
    for path in [*PACKAGE, CORE, WORKER]:
        assert not [
            n for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Assert)
        ], path


def test_the_holder_kind_is_spelled_once() -> None:
    spelled = [
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        for value in _strings(path)
        if value == "studio.final_cut"
    ]
    assert spelled == ["db/models/studio.py"]


def test_both_song_deletes_refuse_a_cut_in_flight_and_release_the_holds() -> None:
    """A cascade runs no Python: each delete checks and releases in its own transaction."""
    for path, suffix in (
        (SRC / "studio/services/track_audio.py", "audio"),
        (SRC / "studio/services/track.py", "track"),
    ):
        text = path.read_text()
        assert f"cuts.has_in_flight_for_{suffix}" in text, path
        assert f"cuts.hold_ids_of_{suffix}" in text, path
        assert "FinalCutInProgress" in text, path


def test_no_log_call_carries_user_text_or_a_storage_key() -> None:
    forbidden = {"prompt", "title", "filename", "storage_key", "key", "error", "message", "plan"}
    for path in [*PACKAGE, WORKER, REPOSITORY]:
        for node in ast.walk(ast.parse(path.read_text())):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
            ):
                named = {keyword.arg for keyword in node.keywords}
                assert not named & forbidden, (path.name, named & forbidden)
                assert node.func.attr != "exception", path.name  # it would render the message
