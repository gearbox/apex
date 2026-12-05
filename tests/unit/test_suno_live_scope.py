"""The opt-in live test must use the configured product grant."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from tests.live import test_suno_live
from tests.suno_support import token_set

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("scope", [None, "library:read download", "library:read download extra"])
def test_live_test_rejects_missing_or_different_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str | None
) -> None:
    tokens_path = tmp_path / "tokens.json"
    tokens_path.write_text(json.dumps({"refresh_token": "refresh", "scope": scope}))
    monkeypatch.setenv("SUNO_LIVE_TOKENS_FILE", str(tokens_path))
    monkeypatch.setattr(
        test_suno_live,
        "Settings",
        lambda: SimpleNamespace(suno_scopes="library:read download profile:read"),
    )
    with pytest.raises(AssertionError, match="scope must exactly match"):
        test_suno_live._inputs()


def test_live_test_preserves_scope_if_refresh_omits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens_path = tmp_path / "tokens.json"
    tokens_path.write_text(json.dumps({"refresh_token": "old", "scope": "download library:read"}))
    (tmp_path / "suno_spike_client.json").write_text("{}")
    monkeypatch.setenv("SUNO_LIVE_TOKENS_FILE", str(tokens_path))
    monkeypatch.delenv("SUNO_LIVE_CLIENT_FILE", raising=False)
    monkeypatch.setattr(
        test_suno_live, "Settings", lambda: SimpleNamespace(suno_scopes="library:read download")
    )
    assert test_suno_live._inputs()[2] == "old"
    test_suno_live._write_tokens(tokens_path, token_set(scope=None))
    assert json.loads(tokens_path.read_text())["scope"] == "download library:read"
