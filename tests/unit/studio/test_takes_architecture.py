"""The prompt's verification greps for shot takes (S4b), as durable tests."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
SRC = ROOT / "src"
TAKE_SERVICES = sorted((SRC / "api/services/studio_takes").glob("*.py"))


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


def test_the_take_package_is_not_empty() -> None:
    assert {path.name for path in TAKE_SERVICES} >= {
        "__init__.py",
        "events.py",
        "request.py",
        "submitter.py",
        "views.py",
    }


def test_the_pure_core_imports_nothing_but_the_studios_pure_modules() -> None:
    imported = _imported(SRC / "studio/takes.py")
    for module in imported:
        assert not module.startswith(("src.api", "src.db", "src.integrations", "src.workers")), (
            module
        )
    assert {m for m in imported if m.startswith("src.")} <= {
        "src.core.enums",
        "src.core.library_ref",
        "src.studio.constraints",
        "src.studio.validation",
        "src.studio.storyboard",
    }


def test_the_fingerprint_names_its_exclusion_and_nothing_hashes_the_prompt() -> None:
    """``rg prompt src/studio/takes.py | rg -i fingerprint`` finds only the exclusion comment."""
    both = [
        line.strip()
        for line in (SRC / "studio/takes.py").read_text().splitlines()
        if "prompt" in line.lower() and "fingerprint" in line.lower()
    ]
    assert len(both) == 1
    assert both[0].startswith("#")
    assert "NOT" in both[0]


def test_the_request_side_never_calls_the_generation_service() -> None:
    """A render only queues: Wan accepts a task inside ``generate``, so a call here would be one
    upstream call per shot in one HTTP request."""
    names = _names(SRC / "api/services/studio_takes/request.py")
    assert "GenerationService" not in names
    assert "generate" not in names
    for path in (SRC / "api/services/studio_takes/request.py", SRC / "api/routes/studio_takes.py"):
        assert not any(m.startswith("src.api.services.generation") for m in _imported(path)), path


def test_only_the_submitter_joins_the_studio_to_the_generation_service() -> None:
    offenders = {
        path.relative_to(ROOT).as_posix()
        for path in SRC.rglob("*.py")
        if "GenerationService" in _names(path)
        and "src.studio" in " ".join(_imported(path))
        and path.relative_to(SRC).as_posix()
        not in {
            "api/services/studio_takes/submitter.py",
            "workers/studio_take.py",
            "api/dependencies/common.py",  # the composition root wires everything
        }
    }
    assert offenders == set()
    studio_files = [*SRC.glob("studio/**/*.py")]
    for path in studio_files:
        assert not any(m.startswith("src.api.services.generation") for m in _imported(path)), path


def test_the_library_filters_hidden_jobs_without_knowing_the_studio() -> None:
    text = (SRC / "db/repositories/library.py").read_text()
    assert text.count("hidden_from_library") >= 3  # the listing, the descendants and their count
    for path in [*SRC.glob("api/services/library*.py"), SRC / "db/repositories/library.py"]:
        assert not [m for m in _imported(path) if m.startswith("src.studio")], path


def test_every_path_that_removes_a_pick_releases_its_hold() -> None:
    """Unpick and re-pick (request.py), an audio delete and a track delete: a cascade runs no
    Python, so each releases the holds itself, in its own transaction."""
    request = (SRC / "api/services/studio_takes/request.py").read_text()
    assert request.count("self._holds.release(") >= 2
    assert "hold_ids_of_audio" in (SRC / "studio/services/track_audio.py").read_text()
    assert "hold_ids_of_track" in (SRC / "studio/services/track.py").read_text()
    for path in (SRC / "studio/services/track_audio.py", SRC / "studio/services/track.py"):
        assert "has_in_flight_for_" in path.read_text(), path


def test_the_take_repository_never_commits_or_flushes() -> None:
    assert not re.search(
        r"session\.(commit|flush|rollback)\(", (SRC / "db/repositories/studio_takes.py").read_text()
    )


def test_the_worker_module_does_not_load_the_generation_stack_at_import() -> None:
    """The API process imports the worker class alone; only the standalone entry builds the stack."""
    top_level = {
        node.module
        for node in ast.parse((SRC / "workers/studio_take.py").read_text()).body
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert not {m for m in top_level if "generation" in m or "wan" in m or "model_studio" in m}


def test_a_take_holds_its_file_with_a_dotted_holder_kind() -> None:
    from src.db.models.studio import SHOT_PICK_HOLDER_KIND

    assert SHOT_PICK_HOLDER_KIND == "studio.shot_pick"


def test_no_log_call_carries_a_prompt() -> None:
    """Logs of the take code are ids, counts and codes: no argument may name the prompt."""
    for path in [
        *TAKE_SERVICES,
        SRC / "workers/studio_take.py",
        SRC / "db/repositories/studio_takes.py",
    ]:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "logger"
            ):
                for keyword in node.keywords:
                    assert "prompt" not in ast.dump(keyword.value).lower(), (path, keyword.arg)
                    assert keyword.arg not in {"prompt", "text", "error", "message"}, (
                        path,
                        keyword.arg,
                    )
