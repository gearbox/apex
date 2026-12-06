"""The opt-in Suno probes accept grants for scopes Apex actually requested."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from tests.live.test_suno_live import _inputs, _write_tokens, scope_problem
from tests.suno_support import token_set

if TYPE_CHECKING:
    from pathlib import Path

_IMPORT_REQUEST = frozenset(
    {"api:v0", "library:read", "download", "offline_access", "profile:read"}
)
_GENERATE_REQUEST = _IMPORT_REQUEST | {"credits:spend"}
_REQUESTABLE = _GENERATE_REQUEST | {"profile:write", "library:write"}
_IMPORT_GRANT = "api:v0 library:read download offline_access profile:read visuals"


@pytest.mark.parametrize(
    ("granted", "allowed", "expected"),
    [
        (_IMPORT_GRANT, (_IMPORT_REQUEST,), None),
        (
            f"{_IMPORT_GRANT} credits:spend",
            (_IMPORT_REQUEST, _GENERATE_REQUEST),
            None,
        ),
        (_IMPORT_GRANT, (_GENERATE_REQUEST,), "problem"),
        (
            _IMPORT_GRANT,
            (_IMPORT_REQUEST - {"profile:read"},),
            "problem",
        ),
        (
            "api:v0 library:read offline_access profile:read visuals",
            (_IMPORT_REQUEST,),
            "problem",
        ),
        (None, (_IMPORT_REQUEST,), "problem"),
        ("", (_IMPORT_REQUEST,), "problem"),
    ],
    ids=[
        "implicit-visuals",
        "import-probe-accepts-generation-grant",
        "generation-needs-spend",
        "config-without-profile-read",
        "missing-requested-scope",
        "scope-absent",
        "scope-empty",
    ],
)
def test_scope_problem_uses_only_requestable_product_scopes(
    granted: str | None, allowed: tuple[frozenset[str], ...], expected: str | None
) -> None:
    problem = scope_problem(granted, allowed=allowed, requestable=_REQUESTABLE)

    assert (problem is None) is (expected is None)
    if expected is not None:
        assert problem is not None


def test_inputs_returns_recorded_scope_and_refresh_write_preserves_it_if_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tokens_path = tmp_path / "tokens.json"
    tokens_path.write_text(json.dumps({"refresh_token": "old", "scope": _IMPORT_GRANT}))
    client_path = tmp_path / "suno_spike_client.json"
    client_path.write_text("{}")
    monkeypatch.setenv("SUNO_LIVE_TOKENS_FILE", str(tokens_path))
    monkeypatch.setenv("SUNO_LIVE_CLIENT_FILE", str(client_path))

    inputs = _inputs()
    assert (inputs.tokens_path, inputs.refresh_token, inputs.scope) == (
        tokens_path,
        "old",
        _IMPORT_GRANT,
    )

    _write_tokens(tokens_path, token_set(scope=None))

    assert json.loads(tokens_path.read_text())["scope"] == _IMPORT_GRANT
