"""Promo remains pure, and stored v4 snapshots stay readable after its optional field is added."""

from __future__ import annotations

import ast
from pathlib import Path

import msgspec
import pytest

from src.studio.planner.context import RunContextSnapshot

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PROMO = ROOT / "src/studio/promo"
RUN_SERVICE = ROOT / "src/studio/services/run.py"
INTAKE = ROOT / "src/studio/services/run_kinds/intake.py"


def test_promo_modules_import_no_database_graph_or_http_clients() -> None:
    banned = {"langgraph", "sqlalchemy", "httpx"}
    for path in PROMO.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            else:
                continue
            assert not {module.split(".")[0] for module in modules} & banned, path


def test_submit_path_does_not_import_a_handler_or_graph() -> None:
    for path in (RUN_SERVICE, INTAKE):
        tree = ast.parse(path.read_text())
        imported = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module is not None
        }
        assert not any("planner.graphs" in module for module in imported), path
        assert not any("run_kinds.promo" in module for module in imported), path


def test_a_stored_v4_snapshot_without_promo_still_decodes() -> None:
    stored = {
        "snapshot_version": 4,
        "track_title": "Track",
        "artist": None,
        "concept": None,
        "content_rating": "sfw",
        "plan_version_id": None,
        "plan_content_hash": None,
        "current_plan": None,
        "lyrics_version_id": None,
        "lyrics_content_hash": None,
    }
    decoded = msgspec.convert(stored, RunContextSnapshot)
    assert decoded.snapshot_version == 4
    assert decoded.promo is None
