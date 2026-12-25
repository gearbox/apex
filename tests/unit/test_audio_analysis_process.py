"""Startup and lifecycle contract of the standalone audio-analysis process."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, Mock

import pytest
from structlog.testing import capture_logs

from src.workers import audio_analysis
from tests.unit.helpers import hermetic_settings

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def _settings(checkpoint_dir: Path, **overrides: Any) -> Any:
    values: dict[str, object] = {
        "jwt_secret_key": "test-audio-analysis-process-key-is-long-enough-32",
        "studio_enabled": True,
        "r2_account_id": "account-do-not-log",
        "r2_access_key_id": "access-do-not-log",
        "r2_secret_access_key": "secret-do-not-log",
        "audio_analysis_checkpoint_dir": checkpoint_dir,
    }
    values.update(overrides)
    return hermetic_settings(**values)


def test_build_musical_analyzer_passes_checkpoint_directory_and_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.audio_analysis.beat_this_tracker as tracker_module

    settings = _settings(
        tmp_path,
        audio_analysis_checkpoint="small0",
        audio_analysis_torch_threads=4,
    )
    tracker = SimpleNamespace(name="fake/small0")
    build_tracker = Mock(return_value=tracker)
    monkeypatch.setattr(tracker_module, "BeatThisTracker", build_tracker)

    analyzer = audio_analysis.build_musical_analyzer(settings)

    build_tracker.assert_called_once_with("small0", checkpoint_dir=tmp_path, threads=4)
    assert analyzer.name == "fake/small0+key/kk-v1"


def test_main_check_returns_preflight_result_without_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.core import config as config_module
    from src.core import logging as logging_module

    settings = _settings(tmp_path)
    monkeypatch.setattr(sys, "argv", ["audio-analysis", "--check"])
    monkeypatch.setattr(config_module, "get_settings", lambda: settings)
    monkeypatch.setattr(logging_module, "configure_logging", Mock())
    check = Mock(return_value=7)
    serve = AsyncMock(return_value=0)
    monkeypatch.setattr(audio_analysis, "_check", check)
    monkeypatch.setattr(audio_analysis, "_serve", serve)

    assert audio_analysis.main() == 7

    check.assert_called_once_with(settings)
    serve.assert_not_called()


def test_main_serves_until_sigterm_and_returns_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.core import config as config_module
    from src.core import logging as logging_module

    settings = _settings(tmp_path)
    monkeypatch.setattr(sys, "argv", ["audio-analysis"])
    monkeypatch.setattr(config_module, "get_settings", lambda: settings)
    monkeypatch.setattr(logging_module, "configure_logging", Mock())

    async def wait_for_sigterm(_settings: object, shutdown: asyncio.Event) -> int:
        asyncio.get_running_loop().call_soon(os.kill, os.getpid(), signal.SIGTERM)
        await shutdown.wait()
        return 0

    monkeypatch.setattr(audio_analysis, "_run", wait_for_sigterm)

    assert audio_analysis.main() == 0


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
    shutdown = asyncio.Event()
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


async def test_serving_startup_failure_returns_one_before_opening_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import src.db as db_module

    settings = _settings(tmp_path)
    init_db = Mock(side_effect=AssertionError("database must not open"))
    monkeypatch.setattr(db_module, "init_db", init_db)

    with capture_logs() as logs:
        result = await audio_analysis._run(settings, asyncio.Event())

    assert result == 1
    assert [entry["event"] for entry in logs] == ["audio_analysis_worker.checkpoint_missing"]
    init_db.assert_not_called()


async def test_redis_pools_close_when_worker_start_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "final0.ckpt").touch()
    settings = _settings(tmp_path, redis_url="redis://:test-password@redis:6379/0")
    events: list[str] = []
    monkeypatch.setattr(audio_analysis, "build_musical_analyzer", Mock(return_value=object()))
    import src.api.services.storage as storage_module
    import src.core.redis as redis_module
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
        def __init__(self, **_kwargs: object) -> None:
            events.append("runner-open")

    class FakeWorker:
        def __init__(self, **_kwargs: object) -> None:
            events.append("worker-open")

        async def start(self) -> None:
            events.append("worker-start")
            raise RuntimeError("worker failed to start")

        async def stop(self) -> None:
            events.append("worker-stop")

    def init_db(*_args: object, **_kwargs: object) -> FakeDatabase:
        events.append("database-open")
        return FakeDatabase()

    def init_auth_pool(*_args: object, **_kwargs: object) -> None:
        events.append("redis-auth-open")

    def init_operational_pool(*_args: object, **_kwargs: object) -> None:
        events.append("redis-operational-open")

    async def close_pools() -> None:
        events.append("redis-close")

    monkeypatch.setattr(db_module, "init_db", init_db)
    monkeypatch.setattr(storage_module, "R2StorageService", FakeStorage)
    monkeypatch.setattr(redis_module, "init_redis_pool", init_auth_pool)
    monkeypatch.setattr(redis_module, "init_operational_redis_pool", init_operational_pool)
    monkeypatch.setattr(redis_module, "close_redis_pool", close_pools)
    monkeypatch.setattr("src.api.services.audio_analysis.runner.AudioAnalysisRunner", FakeRunner)
    monkeypatch.setattr(audio_analysis, "AudioAnalysisWorker", FakeWorker)

    with pytest.raises(RuntimeError, match="worker failed to start"):
        await audio_analysis._run(settings, asyncio.Event())

    assert events == [
        "database-open",
        "redis-auth-open",
        "redis-operational-open",
        "storage-open",
        "runner-open",
        "worker-open",
        "worker-start",
        "worker-stop",
        "storage-close",
        "database-close",
        "redis-close",
    ]
