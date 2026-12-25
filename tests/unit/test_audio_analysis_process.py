"""Startup and lifecycle contract of the standalone audio-analysis process."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import pytest
from structlog.testing import capture_logs

from src.workers import audio_analysis
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _settings(checkpoint_dir: Path, **overrides: Any) -> Any:
    values: dict[str, object] = {
        "studio_enabled": True,
        "r2_account_id": "account-do-not-log",
        "r2_access_key_id": "access-do-not-log",
        "r2_secret_access_key": "secret-do-not-log",
        "audio_analysis_checkpoint_dir": checkpoint_dir,
    }
    values.update(overrides)
    return hermetic_settings(**values)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"studio_enabled": False}, "audio_analysis_worker.studio_disabled"),
        ({"r2_account_id": ""}, "audio_analysis_worker.r2_not_configured"),
    ],
)
def test_process_startup_failure_logs_one_safe_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object], reason: str
) -> None:
    settings = _settings(tmp_path, **overrides)
    build = Mock(side_effect=AssertionError("model must not load"))
    monkeypatch.setattr(audio_analysis, "build_musical_analyzer", build)

    with capture_logs() as logs:
        result = audio_analysis._check(settings)

    assert result == 1
    assert [entry["event"] for entry in logs] == [reason]
    assert "do-not-log" not in str(logs)
    build.assert_not_called()


def test_missing_checkpoint_logs_one_event_without_its_path_or_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(tmp_path, audio_analysis_checkpoint="small0")
    build = Mock(side_effect=AssertionError("model must not load"))
    monkeypatch.setattr(audio_analysis, "build_musical_analyzer", build)

    with capture_logs() as logs:
        result = audio_analysis._check(settings)

    assert result == 1
    assert [entry["event"] for entry in logs] == ["audio_analysis_worker.checkpoint_missing"]
    assert str(tmp_path) not in str(logs)
    assert "small0" not in str(logs)
    build.assert_not_called()


def test_model_load_failure_logs_only_the_exception_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "final0.ckpt").touch()
    settings = _settings(tmp_path)
    monkeypatch.setattr(
        audio_analysis,
        "build_musical_analyzer",
        Mock(side_effect=RuntimeError("private checkpoint detail")),
    )

    with capture_logs() as logs:
        result = audio_analysis._check(settings)

    assert result == 1
    assert [entry["event"] for entry in logs] == ["audio_analysis_worker.model_load_failed"]
    assert logs[0]["exc_type"] == "RuntimeError"
    assert "private checkpoint detail" not in str(logs)
    assert "final0" not in str(logs)


def test_check_loads_the_model_without_opening_any_service_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "final0.ckpt").touch()
    settings = _settings(tmp_path)
    build = Mock(return_value=object())
    monkeypatch.setattr(audio_analysis, "build_musical_analyzer", build)
    import src.api.services.storage as storage_module
    import src.core.redis as redis_module
    import src.db as db_module

    open_connection = Mock(side_effect=AssertionError("check must not open connections"))
    monkeypatch.setattr(db_module, "init_db", open_connection)
    monkeypatch.setattr(storage_module, "R2StorageService", open_connection)
    monkeypatch.setattr(redis_module, "init_redis_pool", open_connection)
    monkeypatch.setattr(redis_module, "init_operational_redis_pool", open_connection)

    with capture_logs() as logs:
        result = audio_analysis._check(settings)

    assert result == 0
    assert [entry["event"] for entry in logs] == ["audio_analysis_worker.check_passed"]
    build.assert_called_once_with(settings)
    open_connection.assert_not_called()


async def test_normal_run_loads_model_first_and_closes_resources_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "final0.ckpt").touch()
    settings = _settings(tmp_path)
    events: list[str] = []
    analyzer = object()

    def build(_settings: object) -> object:
        events.append("model")
        return analyzer

    monkeypatch.setattr(audio_analysis, "build_musical_analyzer", build)
    import src.api.services.storage as storage_module
    import src.db as db_module

    class FakeDatabase:
        session_factory = object()

        async def close(self) -> None:
            events.append("database-close")

    class FakeStorage:
        def __init__(self, _settings: object) -> None:
            events.append("storage-open")

        async def close(self) -> None:
            events.append("storage-close")

    class FakeRunner:
        def __init__(self, **kwargs: object) -> None:
            assert kwargs["analyzer"] is analyzer
            events.append("runner-open")

    class FakeWorker:
        def __init__(self, **kwargs: object) -> None:
            assert kwargs["interval_seconds"] == settings.audio_analysis_poll_interval_seconds

        async def start(self) -> None:
            events.append("worker-start")

        async def stop(self) -> None:
            events.append("worker-stop")

    def init_db(*_args: object, **_kwargs: object) -> FakeDatabase:
        events.append("database-open")
        return FakeDatabase()

    monkeypatch.setattr(db_module, "init_db", init_db)
    monkeypatch.setattr(storage_module, "R2StorageService", FakeStorage)
    monkeypatch.setattr("src.api.services.audio_analysis.runner.AudioAnalysisRunner", FakeRunner)
    monkeypatch.setattr(audio_analysis, "AudioAnalysisWorker", FakeWorker)
    shutdown = __import__("asyncio").Event()
    shutdown.set()

    with capture_logs() as logs:
        result = await audio_analysis._run(settings, shutdown)

    assert result == 0
    assert events == [
        "model",
        "database-open",
        "storage-open",
        "runner-open",
        "worker-start",
        "worker-stop",
        "storage-close",
        "database-close",
    ]
    ready = next(entry for entry in logs if entry["event"] == "audio_analysis_worker.ready")
    assert ready["checkpoint"] == "final0"
    assert ready["torch_threads"] == settings.audio_analysis_torch_threads
    assert isinstance(ready["model_load_ms"], int)
