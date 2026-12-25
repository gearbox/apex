"""C4: the boundary of ``src/audio_analysis`` and the rule that the API never loads PyTorch."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SRC = _ROOT / "src"
_FORBIDDEN_IN_CONTEXT = ("src.api", "src.db", "litestar", "sqlalchemy")
_TORCH = ("torch", "torchaudio", "beat_this")


def _imports(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
            names.append(node.module)
    return names


def _under(name: str, prefixes: tuple[str, ...]) -> bool:
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in prefixes)


def test_the_context_has_modules() -> None:
    assert len(list((_SRC / "audio_analysis").rglob("*.py"))) >= 6


@pytest.mark.parametrize(
    "path",
    sorted((_SRC / "audio_analysis").rglob("*.py")),
    ids=lambda path: path.name,
)
def test_the_context_imports_no_api_database_or_framework(path: Path) -> None:
    bad = [name for name in _imports(path) if _under(name, _FORBIDDEN_IN_CONTEXT)]

    assert bad == []


def test_no_module_under_src_imports_torch_or_beat_this() -> None:
    offenders: list[str] = []
    for path in _SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {
            child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module is not None:
                names = [node.module]
            else:
                continue
            for name in names:
                if not _under(name, _TORCH):
                    continue
                in_function = False
                parent = parents.get(node)
                while parent is not None:
                    if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        in_function = True
                        break
                    parent = parents.get(parent)
                if path.name != "beat_this_tracker.py" or not in_function:
                    offenders.append(f"{path.relative_to(_ROOT)}:{node.lineno}: {name}")

    assert offenders == []


@pytest.mark.parametrize("module", ["src.api.app", "src.workers.audio_analysis"])
def test_importing_process_modules_leaves_torch_out_of_the_interpreter(module: str) -> None:
    code = (
        "import json, sys\n"
        f"import {module}\n"
        "print(json.dumps(sorted(m for m in ('torch', 'torchaudio', 'beat_this') "
        "if m in sys.modules)))\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed arguments, no input
        [sys.executable, "-c", code],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert json.loads(result.stdout.strip().splitlines()[-1]) == []
