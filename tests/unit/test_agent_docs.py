"""The agent docs stay small, routed, current and true to the tree.

Root ``CLAUDE.md`` loads into every Claude Code session; scoped docs load only when
their files are touched. These tests keep that split from eroding.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
ROOT_DOC = ROOT / "CLAUDE.md"
RULES_DIR = ROOT / ".claude" / "rules"
ROOT_BUDGET_BYTES = 16 * 1024
SCOPED_BUDGET_BYTES = 20 * 1024
_NESTED_DOC_ROOTS = ("src", "tests", "alembic")
_REPO_PATH = re.compile(r"`((?:src|tests|docs|alembic|legal|tools|config)/[^`\s]+)`")
_SCOPED_REF = re.compile(r"`((?:src|tests|alembic)/[\w./-]*CLAUDE\.md|docs/agents/[\w.-]+\.md)`")
_GLOB_ITEM = re.compile(r'^\s+-\s+"([^"]+)"\s*$')
_NOT_A_LITERAL_PATH = frozenset("{}*<>…")


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _scoped_docs() -> list[Path]:
    nested = [
        doc
        for top in _NESTED_DOC_ROOTS
        for doc in (ROOT / top).rglob("CLAUDE.md")
        if "__pycache__" not in doc.parts
    ]
    return sorted([*nested, *(ROOT / "docs" / "agents").glob("*.md")])


def _pointer_rules() -> list[Path]:
    return sorted(RULES_DIR.glob("*.md"))


def _all_docs() -> list[Path]:
    return [ROOT_DOC, *_scoped_docs(), *_pointer_rules()]


def _split_front_matter(text: str) -> tuple[list[str], str]:
    lines = text.splitlines()
    assert lines and lines[0] == "---", "a pointer rule starts with front matter"
    end = lines.index("---", 1)
    return lines[1:end], "\n".join(lines[end + 1 :])


def _load_gen_map() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_map", ROOT / "tools" / "gen_map.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_root_doc_fits_its_budget() -> None:
    size = len(ROOT_DOC.read_bytes())
    assert size <= ROOT_BUDGET_BYTES, f"CLAUDE.md is {size} B: move area rules to a scoped doc"


@pytest.mark.parametrize("doc", _scoped_docs(), ids=_rel)
def test_every_scoped_doc_fits_its_budget(doc: Path) -> None:
    size = len(doc.read_bytes())
    assert size <= SCOPED_BUDGET_BYTES, f"{_rel(doc)} is {size} B: split it by subdirectory"


def test_the_root_doc_imports_nothing() -> None:
    """An ``@path`` import is loaded at launch, which would undo the split."""
    imports = [line for line in ROOT_DOC.read_text().splitlines() if line.lstrip().startswith("@")]
    assert not imports, imports


def test_the_routing_table_names_exactly_the_scoped_docs() -> None:
    routed = set(_SCOPED_REF.findall(ROOT_DOC.read_text()))
    present = {_rel(doc) for doc in _scoped_docs()}
    assert routed == present, {"not routed": present - routed, "routed, missing": routed - present}


@pytest.mark.parametrize("rule", _pointer_rules(), ids=_rel)
def test_every_pointer_rule_matches_files_and_names_one_scoped_doc(rule: Path) -> None:
    front, body = _split_front_matter(rule.read_text())
    assert front[0] == "paths:", front
    globs = [match.group(1) for line in front[1:] if (match := _GLOB_ITEM.match(line))]
    assert globs, "a pointer rule lists at least one quoted glob"
    unmatched = [pattern for pattern in globs if not any(ROOT.glob(pattern))]
    assert not unmatched, unmatched
    targets = _SCOPED_REF.findall(body)
    assert len(targets) == 1, targets
    assert (ROOT / targets[0]).is_file(), targets[0]
    assert len(body.strip().splitlines()) <= 3, "a pointer rule points; content lives in the doc"


@pytest.mark.parametrize("doc", _all_docs(), ids=_rel)
def test_every_repo_path_a_doc_names_exists(doc: Path) -> None:
    named = (
        re.split(r"#|::", path, maxsplit=1)[0].rstrip("/")
        for path in _REPO_PATH.findall(doc.read_text())
    )
    missing = [
        path
        for path in named
        if not _NOT_A_LITERAL_PATH.intersection(path) and not (ROOT / path).exists()
    ]
    assert not missing, missing


def test_the_module_map_is_current() -> None:
    gen_map = _load_gen_map()
    committed = (ROOT / gen_map.MAP_PATH).read_text(encoding="utf-8")
    assert committed == gen_map.render(ROOT), "docs/MAP.md is stale: run `make map`"


def test_a_module_without_a_docstring_is_refused(tmp_path: Path) -> None:
    gen_map = _load_gen_map()
    package = tmp_path / "src" / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "bare.py").write_text("X = 1\n")
    with pytest.raises(gen_map.MissingDocstringError) as raised:
        gen_map.render(tmp_path)
    assert raised.value.paths == ["src/pkg/bare.py"]


def test_a_summary_is_one_line_without_rst_markup_and_bounded() -> None:
    gen_map = _load_gen_map()
    source = '"""Uses :class:`~src.a.B` and ``c``\nover two lines.\n\nSecond paragraph."""\n'
    assert gen_map.summarize(source, "m.py") == "Uses `src.a.B` and `c` over two lines."
    long = '"""' + "x" * 400 + '"""\n'
    summary = gen_map.summarize(long, "m.py")
    assert summary is not None
    assert len(summary) == gen_map.MAX_SUMMARY
    assert summary.endswith("…")
