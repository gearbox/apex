"""Boundaries of ``src/integrations`` and of the Suno link (SL-1, prompt §1)."""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "src"
_INTEGRATIONS = _SRC / "integrations"
_THIRD_PARTY_ALLOWED = frozenset({"httpx", "msgspec", "structlog", "cryptography"})
_ORCHESTRATORS = frozenset(
    {
        "src/api/services/suno_import.py",
        "src/api/services/suno_analysis.py",
        # Fifth module joining the Suno adapter and Studio: imports, then leaves artwork setting
        # to the studio's own service after the upload transaction commits.
        "src/api/services/suno_cover.py",
        "src/api/services/suno_generation/processor.py",
        "src/api/services/suno_generation/keep.py",
    }
)
# The request and read sides of Suno generation know nothing of the adapter.
_ADAPTER_FREE = (
    "src/api/services/suno_generation/submit.py",
    "src/api/services/suno_generation/queries.py",
    "src/api/services/suno_generation/payload.py",
)


def _absolute(node: ast.ImportFrom, path: Path) -> str:
    """The module an ``ImportFrom`` names, with a relative one resolved against ``path``."""
    if node.level == 0:
        assert node.module is not None
        return node.module
    package = path.relative_to(_ROOT).with_suffix("").parts[: -node.level]
    return ".".join((*package, node.module) if node.module else package)


def _imports(path: Path) -> set[str]:
    """Every module ``path`` imports, ``TYPE_CHECKING`` blocks and function bodies included."""
    tree = ast.parse(path.read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = _absolute(node, path)
            found.add(module)
            # ``from src import studio`` names a package too.
            found.update(f"{module}.{alias.name}" for alias in node.names)
    return found


def _under(module: str, package: str) -> bool:
    return module == package or module.startswith(f"{package}.")


def _sources(root: Path) -> list[Path]:
    files = sorted(root.rglob("*.py"))
    assert files, f"no source under {root}"
    return files


def _allowed(module: str) -> bool:
    top = module.split(".")[0]
    if top in sys.stdlib_module_names or top in _THIRD_PARTY_ALLOWED:
        return True
    if top == "src":
        return module == "src" or _under(module, "src.core") or _under(module, "src.integrations")
    return False


def test_integrations_import_only_the_standard_library_their_http_stack_and_core() -> None:
    offenders = {
        f"{path.relative_to(_ROOT)}: {module}"
        for path in _sources(_INTEGRATIONS)
        for module in _imports(path)
        if not _allowed(module)
    }

    assert not offenders


def test_core_does_not_import_api() -> None:
    offenders = {
        f"{path.relative_to(_ROOT)}: {module}"
        for path in _sources(_SRC / "core")
        for module in _imports(path)
        if _under(module, "src.api")
    }

    assert not offenders


def test_the_allow_list_refuses_every_app_layer() -> None:
    """Guards the test above against allowing too much."""
    for module in ("src.studio", "src.api.services", "src.db.models", "src.workers", "pydantic"):
        assert not _allowed(module), module
    for module in ("src.core.external_providers", "src.integrations.suno.port", "asyncio", "httpx"):
        assert _allowed(module), module


def test_nothing_in_the_application_imports_mcp() -> None:
    offenders = {
        str(path.relative_to(_ROOT))
        for path in _sources(_SRC)
        for module in _imports(path)
        if _under(module, "mcp")
    }

    assert not offenders


def test_mcp_is_not_a_dependency() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())["project"]
    names = [
        requirement.split(";")[0].split("[")[0].split(">")[0].split("=")[0].strip().lower()
        for requirement in project["dependencies"]
    ]

    assert "httpx" in names  # the parse above finds names
    assert "mcp" not in names


def test_only_the_orchestrators_join_suno_and_the_studio() -> None:
    both = {
        path.relative_to(_ROOT).as_posix()
        for path in _sources(_SRC)
        if any(_under(m, "src.integrations.suno") for m in _imports(path))
        and any(_under(m, "src.studio") for m in _imports(path))
    }

    assert both == _ORCHESTRATORS


def test_the_generation_request_and_read_sides_never_import_an_integration() -> None:
    for name in _ADAPTER_FREE:
        offenders = {m for m in _imports(_ROOT / name) if _under(m, "src.integrations")}
        assert not offenders, name


def test_rest_adapter_and_port_do_not_expose_creation_or_streaming() -> None:
    from src.integrations.suno.http_client import HttpSunoClient
    from src.integrations.suno.port import SunoClientPort

    for method in ("create_song", "open_stream"):
        assert not hasattr(HttpSunoClient, method)
        assert not hasattr(SunoClientPort, method)
