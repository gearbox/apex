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
_TORCH = ("torch", "beat_this")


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
    offenders = sorted(
        f"{path.relative_to(_ROOT)}: {name}"
        for path in _SRC.rglob("*.py")
        for name in _imports(path)
        if _under(name, _TORCH)
    )

    assert offenders == []


def test_importing_the_app_leaves_torch_out_of_the_interpreter() -> None:
    code = (
        "import json, sys\n"
        "import src.api.app\n"
        "print(json.dumps(sorted(m for m in ('torch', 'beat_this') if m in sys.modules)))\n"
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
