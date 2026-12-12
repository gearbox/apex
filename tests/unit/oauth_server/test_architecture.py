"""C1 (D13): the authorization server core stays extractable.

That nothing under ``src`` imports the MCP SDK is asserted by
``tests/unit/test_integrations_architecture.py``.
"""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_CORE = _ROOT / "src" / "oauth_server"
_THIRD_PARTY = frozenset({"msgspec", "structlog"})


def _imports(path: Path) -> set[str]:
    """Every module ``path`` imports, ``TYPE_CHECKING`` blocks and function bodies included."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: relative import"
            assert node.module is not None
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _allowed(module: str) -> bool:
    top = module.split(".")[0]
    if top in sys.stdlib_module_names or top in _THIRD_PARTY:
        return True
    return module == "src.oauth_server" or module.startswith("src.oauth_server.")


def test_core_imports_only_allowed_modules() -> None:
    sources = sorted(_CORE.rglob("*.py"))
    assert sources

    offenders = {
        f"{path.name}: {module}"
        for path in sources
        for module in _imports(path)
        if not _allowed(module)
    }

    assert not offenders


def test_the_allow_list_refuses_the_application_and_its_stack() -> None:
    for module in ("src.core", "src.api", "litestar", "sqlalchemy", "redis", "httpx", "src"):
        assert not _allowed(module), module


def test_the_mcp_sdk_is_a_development_dependency_only() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]

    def names(requirements: list[str]) -> set[str]:
        return {r.split(">")[0].split("=")[0].split("[")[0].strip() for r in requirements}

    assert "mcp" in names(project["optional-dependencies"]["dev"])
    assert "mcp" not in names(project["dependencies"])
