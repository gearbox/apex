"""The OpenAPI document describes every success a route can answer, with its schema.

The frontend generates its types from ``/docs/openapi.json``; a success that is not there, or
that is there with an empty schema, leaves it untyped (F2f was blocked by exactly that).
"""

from __future__ import annotations

import ast
import inspect
import json
import textwrap
from typing import TYPE_CHECKING, Any, Final

import pytest
from litestar import status_codes
from litestar.routes import HTTPRoute
from litestar.serialization import encode_json

from src.core.config import get_settings

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from litestar import Litestar

pytestmark = pytest.mark.unit

_NO_BODY: Final = frozenset({"204", "301", "302", "303", "307", "308"})

# Success bodies that are not JSON documents: streams, files, scripts, aisha's internal API.
_UNTYPED_ALLOWED: Final = frozenset(
    {
        ("GET", "/v1/admin/health/stream"),  # SSE
        ("GET", "/v1/events/stream"),  # SSE
        ("GET", "/v1/content/outputs/{output_id}"),  # media bytes
        ("GET", "/v1/content/uploads/{image_id}"),  # media bytes
        ("GET", "/v1/content/feedback/{report_id}"),  # media bytes
        ("GET", "/v1/content/suno-songs/{song_id}"),  # audio stream
        ("GET", "/v1/provisioning/scripts/{variant}/{ref}"),  # shell script
        ("POST", "/v1/internal/gpu-sessions/{session_id}/commands/claim"),  # aisha
        ("POST", "/v1/internal/gpu-sessions/{session_id}/github-token"),  # aisha
    }
)

# Handlers that delegate the status to a helper the AST walk below cannot see.
_DELEGATED: Final[dict[tuple[str, str], set[str]]] = {
    ("POST", "/v1/studio/tracks/{track_id}/imports/suno-song"): {"200", "201"},
    ("POST", "/v1/studio/suno-songs/{song_id}/keep"): {"200", "201"},
}


@pytest.fixture(scope="module")
def app() -> Generator[Litestar]:
    mp = pytest.MonkeyPatch()
    mp.setenv("JWT_SECRET_KEY", "ci-unit-test-secret-key-32-bytes-long")
    mp.setenv("ENABLE_DOCS", "true")
    mp.setenv("AISHA_POLLER_ENABLED", "false")
    get_settings.cache_clear()
    from src.api.app import create_app

    yield create_app()
    mp.undo()
    get_settings.cache_clear()


@pytest.fixture(scope="module")
def schema(app: Litestar) -> dict[str, Any]:
    """The document ``/docs/openapi.json`` serves, built without starting the app's lifespan
    (which would start the workers)."""
    doc: dict[str, Any] = json.loads(encode_json(app.openapi_schema.to_schema()))
    return doc


def _successes(op: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c: r for c, r in op["responses"].items() if c.startswith("2") and c not in _NO_BODY}


def _schema_of(resp: dict[str, Any]) -> dict[str, Any]:
    """The JSON body's schema; ``{}`` when the response documents none."""
    content: dict[str, dict[str, Any]] = resp.get("content") or {}
    media = content.get("application/json", {})
    schema: dict[str, Any] = media.get("schema", {})
    return schema


def _operations(schema: dict[str, Any]) -> Iterator[tuple[str, str, dict[str, Any]]]:
    for path, ops in schema["paths"].items():
        for method, op in ops.items():
            if isinstance(op, dict) and "responses" in op:
                yield method.upper(), path, op


def _statuses_returned(fn: Callable[..., Any]) -> set[str]:
    """Every ``HTTP_2xx_*`` constant the handler's source names (decorator included): a status
    passed to ``Response``, directly or through a local variable."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    return {
        str(getattr(status_codes, node.id))
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id.startswith("HTTP_2")
    } - _NO_BODY


def test_every_json_success_has_a_schema(schema: dict[str, Any]) -> None:
    untyped = sorted(
        (method, path, code)
        for method, path, op in _operations(schema)
        if (method, path) not in _UNTYPED_ALLOWED
        for code, resp in _successes(op).items()
        if not _schema_of(resp)
    )
    assert untyped == []


def test_every_returned_success_status_is_documented(app: Litestar, schema: dict[str, Any]) -> None:
    missing: list[tuple[str, str, str]] = []
    for route in app.routes:
        if not isinstance(route, HTTPRoute):
            continue
        for handler in route.route_handlers:
            for method in handler.http_methods:
                key = (method, route.path_format)
                op = schema["paths"].get(route.path_format, {}).get(method.lower())
                if op is None:
                    continue  # include_in_schema=False
                expected = _statuses_returned(handler.fn) | _DELEGATED.get(key, set())
                missing.extend((*key, c) for c in sorted(expected - set(op["responses"])))
    assert missing == []


@pytest.mark.parametrize(
    ("method", "path", "codes", "ref"),
    [
        ("POST", "/v1/integrations/suno/authorize", {"200"}, "SunoAuthorizeOut"),
        (
            "POST",
            "/v1/studio/tracks/{track_id}/imports/suno-song",
            {"200", "201"},
            "SunoSongImportOut",
        ),
        ("POST", "/v1/studio/suno-songs/{song_id}/keep", {"200", "201"}, "SunoSongImportOut"),
        (
            "POST",
            "/v1/studio/audio/{audio_id}/timelines/imports/suno",
            {"200", "201"},
            "SunoTimelineImportOut",
        ),
        ("POST", "/v1/studio/tracks/{track_id}/runs", {"200", "202"}, "RunOut"),
        (
            "POST",
            "/v1/studio/tracks/{track_id}/versions",
            {"200", "201"},
            "VersionCreateOut",
        ),
        (
            "POST",
            "/v1/studio/tracks/{track_id}/imports/suno",
            {"200", "201"},
            "SunoImportOut",
        ),
        (
            "POST",
            "/v1/studio/audio/{audio_id}/timelines",
            {"200", "201"},
            "TimelineOut",
        ),
        (
            "PUT",
            "/v1/studio/projects/{project_id}",
            {"200", "201"},
            "ProjectProfileOut",
        ),
        (
            "POST",
            "/v1/studio/audio/{audio_id}/storyboards",
            {"200", "201"},
            "StoryboardOut",
        ),
        (
            "POST",
            "/v1/studio/audio/{audio_id}/analysis/imports/suno",
            {"200", "201", "202"},
            "AudioAnalysisOut",
        ),
    ],
)
def test_suno_successes_name_their_schema(
    schema: dict[str, Any], method: str, path: str, codes: set[str], ref: str
) -> None:
    successes = _successes(schema["paths"][path][method.lower()])
    assert set(successes) == codes
    for resp in successes.values():
        assert resp["content"]["application/json"]["schema"] == {
            "$ref": f"#/components/schemas/{ref}"
        }
