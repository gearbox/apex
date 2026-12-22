"""The analyzer's worker shell, the API's sweep worker, and when the sweep starts (S4-BTa)."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from src.api.dependencies import common
from src.core.enums import WorkerMode
from src.workers import audio_analysis as analyzer_module
from src.workers import audio_analysis_sweep as sweep_module
from src.workers.audio_analysis import AudioAnalysisTickError, AudioAnalysisWorker
from src.workers.audio_analysis_sweep import AudioAnalysisSweepError, AudioAnalysisSweepWorker
from tests.unit.helpers import hermetic_settings

pytestmark = pytest.mark.unit

_JWT_SECRET = "test-secret-key-that-is-definitely-long-enough-32bytes"


class _Runner:
    """A claim queue and a job that waits until it is released."""

    def __init__(self, *jobs: object) -> None:
        self.queue = list(jobs)
        self.claims = 0
        self.started: list[object] = []
        self.finished: list[object] = []
        self.release = asyncio.Event()
        self.is_busy = False
        self.closed = 0

    async def claim(self) -> object | None:
        self.claims += 1
        return self.queue.pop(0) if self.queue else None

    async def process(self, job: object) -> None:
        self.started.append(job)
        await self.release.wait()
        self.finished.append(job)

    def close(self) -> None:
        self.closed += 1


def _worker(runner: object, *, drain_timeout_seconds: float = 30.0) -> AudioAnalysisWorker:
    return AudioAnalysisWorker(
        runner=runner,  # type: ignore[arg-type]
        interval_seconds=5.0,
        drain_timeout_seconds=drain_timeout_seconds,
    )


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


# -- the analyzer's worker -----------------------------------------------------------------------


def test_the_analyzer_worker_has_a_stable_name_and_no_lease() -> None:
    worker = _worker(_Runner())

    assert analyzer_module.WORKER_NAME == "audio_analysis"
    assert worker.name == "audio_analysis"
    # Replicas may scale: SKIP LOCKED makes concurrent analyzers safe, so there is no leader.
    assert worker._lease._enabled is False
    assert not hasattr(analyzer_module, "main")


async def test_a_tick_returns_at_once_and_one_job_runs_at_a_time() -> None:
    first, second = MagicMock(id=uuid4()), MagicMock(id=uuid4())
    runner = _Runner(first, second)
    worker = _worker(runner)

    await worker.run_once()  # claims, starts and returns while the analysis runs
    await _settle()
    await worker.run_once()  # busy: nothing more is claimed

    assert (runner.claims, runner.started, worker.is_analyzing) == (1, [first], True)
    runner.release.set()
    await _settle()
    assert not worker.is_analyzing
    await worker.run_once()
    await _settle()
    assert runner.finished == [first, second]


async def test_an_empty_queue_starts_nothing() -> None:
    runner = _Runner()
    worker = _worker(runner)

    await worker.run_once()

    assert (runner.claims, worker.is_analyzing) == (1, False)


async def test_a_thread_left_over_from_a_timeout_blocks_new_claims() -> None:
    runner = _Runner(MagicMock(id=uuid4()))
    runner.is_busy = True  # the runner's analysis thread outlived its deadline
    worker = _worker(runner)

    await worker.run_once()

    assert (runner.claims, worker.is_analyzing) == (0, False)
    runner.is_busy = False
    await worker.run_once()
    assert runner.claims == 1


async def test_a_failed_claim_raises_its_type_only() -> None:
    private = "SELECT ... FROM audio_analysis_jobs DO-NOT-LOG"
    runner = MagicMock(is_busy=False, claim=AsyncMock(side_effect=ValueError(private)))

    with capture_logs() as logs, pytest.raises(AudioAnalysisTickError) as caught:
        await _worker(runner).run_once()

    assert str(caught.value) == "ValueError"
    assert caught.value.__cause__ is None
    (event,) = [e for e in logs if e["event"] == "audio_analysis.tick_failed"]
    assert event["exc_type"] == "ValueError"
    assert "DO-NOT-LOG" not in str(logs)


async def test_a_job_that_raises_is_logged_by_type() -> None:
    runner = MagicMock(
        is_busy=False,
        claim=AsyncMock(return_value=MagicMock(id=uuid4())),
        process=AsyncMock(side_effect=ConnectionError("DO-NOT-LOG")),
    )
    worker = _worker(runner)

    with capture_logs() as logs:
        await worker.run_once()
        await _settle()

    (event,) = [e for e in logs if e["event"] == "audio_analysis.job_failed"]
    assert event["exc_type"] == "ConnectionError"
    assert "DO-NOT-LOG" not in str(logs)


async def test_stop_waits_for_the_job_and_then_closes_the_runner() -> None:
    runner = _Runner(MagicMock(id=uuid4()))
    worker = _worker(runner, drain_timeout_seconds=5.0)
    await worker.run_once()
    await _settle()

    stopping = asyncio.create_task(worker.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    assert runner.closed == 0
    runner.release.set()
    await stopping

    assert (len(runner.finished), runner.closed) == (1, 1)


async def test_stop_cancels_a_job_past_the_drain_budget_and_still_closes_the_runner() -> None:
    runner = _Runner(MagicMock(id=uuid4()))
    worker = _worker(runner, drain_timeout_seconds=0.01)
    await worker.run_once()
    await _settle()

    with capture_logs() as logs:
        await worker.stop()

    assert (worker.is_analyzing, runner.finished, runner.closed) == (False, [], 1)
    assert [e["event"] for e in logs if e["event"] == "audio_analysis.drain_timeout"]


async def test_stop_without_a_job_is_quiet_and_closes_the_runner() -> None:
    runner = _Runner()

    await _worker(runner).stop()

    assert runner.closed == 1


# -- the API's sweep worker ----------------------------------------------------------------------


def _sweep_worker(sweeper: object) -> AudioAnalysisSweepWorker:
    return AudioAnalysisSweepWorker(
        sweeper=sweeper,  # type: ignore[arg-type]
        interval_seconds=60.0,
        redis_client_factory=MagicMock(),
    )


async def test_the_sweep_worker_runs_one_sweep_per_tick() -> None:
    sweeper = MagicMock(sweep=AsyncMock(return_value=0))

    await _sweep_worker(sweeper).run_once()

    sweeper.sweep.assert_awaited_once_with()


def test_the_sweep_worker_has_a_stable_name() -> None:
    assert sweep_module.WORKER_NAME == "audio_analysis_sweep"
    assert _sweep_worker(MagicMock()).name == "audio_analysis_sweep"


async def test_a_failed_sweep_raises_its_type_only() -> None:
    private = "UPDATE audio_analysis_jobs ... DO-NOT-LOG"
    sweeper = MagicMock(sweep=AsyncMock(side_effect=RuntimeError(private)))

    with capture_logs() as logs, pytest.raises(AudioAnalysisSweepError) as caught:
        await _sweep_worker(sweeper).run_once()

    assert str(caught.value) == "RuntimeError"
    assert caught.value.__cause__ is None
    (event,) = [e for e in logs if e["event"] == "audio_analysis.sweep_failed"]
    assert event["exc_type"] == "RuntimeError"
    assert "DO-NOT-LOG" not in str(logs)


# -- wiring --------------------------------------------------------------------------------------


@pytest.fixture
def container(monkeypatch: pytest.MonkeyPatch) -> common.ServiceContainer:
    fresh = common.ServiceContainer()
    fresh.db_manager = MagicMock()
    fresh.event_bus = None
    monkeypatch.setattr(common, "_services", fresh)
    return fresh


async def test_the_sweep_worker_is_built_on_the_settings_and_started(
    container: common.ServiceContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = AsyncMock()
    monkeypatch.setattr(AudioAnalysisSweepWorker, "start", start)
    settings = hermetic_settings(
        audio_analysis_sweep_interval_seconds=7, audio_analysis_max_attempts=3
    )

    worker = await common._start_audio_analysis_sweep_worker(settings, redis_enabled=False)

    assert (worker.name, worker.interval_seconds) == ("audio_analysis_sweep", 7)
    start.assert_awaited_once_with()
    assert container.db_manager is not None


async def test_the_sweep_worker_needs_the_database(container: common.ServiceContainer) -> None:
    container.db_manager = None

    with pytest.raises(RuntimeError, match="database"):
        await common._start_audio_analysis_sweep_worker(hermetic_settings(), redis_enabled=False)


def test_the_request_service_is_registered_for_injection() -> None:
    assert "audio_analysis_request_service" in common.dependencies


def _lifespan_settings(**overrides: Any) -> Any:
    return hermetic_settings(
        jwt_secret_key=_JWT_SECRET,
        redis_url=None,
        # Keep every optional stack unconfigured: only the sweep gate is under test.
        r2_account_id="",
        xai_api_key="",
        vastai_api_key="",
        **overrides,
    )


async def _init(settings: Any, starter: AsyncMock) -> None:
    db_manager = MagicMock(session_factory=MagicMock(), close=AsyncMock())
    with (
        patch("src.api.dependencies.common.get_settings", return_value=settings),
        patch("src.api.dependencies.common.init_db", return_value=db_manager),
        patch("src.api.dependencies.common.init_rate_limiter"),
        # The workers every deployment runs: awaitable stand-ins, which these tests ignore.
        patch("src.api.dependencies.common.TokenCleanupWorker", return_value=AsyncMock()),
        patch("src.api.dependencies.common.AishaJobPoller", return_value=AsyncMock()),
        patch("src.api.dependencies.common.HealthSnapshotWorker", return_value=AsyncMock()),
        patch("src.api.dependencies.common.HealthSnapshotCleanupWorker", return_value=AsyncMock()),
        patch("src.api.dependencies.common._start_audio_analysis_sweep_worker", starter),
    ):
        await common.init_services(settings)
        await common.shutdown_services()


@pytest.mark.parametrize(
    "overrides",
    [
        {},  # the defaults: the studio and the analysis are both off
        {"studio_enabled": True},  # the studio alone
        {"audio_analysis_enabled": True},  # the switch without the studio
        {
            "studio_enabled": True,
            "audio_analysis_enabled": True,
            "worker_mode": WorkerMode.api_only,
        },  # workers run elsewhere
    ],
    ids=["defaults", "studio-only", "switch-only", "api-only"],
)
async def test_the_sweep_worker_is_not_started_unless_the_feature_and_workers_are_on(
    overrides: dict[str, Any],
) -> None:
    starter = AsyncMock()

    await _init(_lifespan_settings(**overrides), starter)

    starter.assert_not_called()


async def test_the_sweep_worker_is_started_and_stopped_with_the_feature_on() -> None:
    worker = MagicMock(stop=AsyncMock(), is_running=True)
    starter = AsyncMock(return_value=worker)

    await _init(_lifespan_settings(studio_enabled=True, audio_analysis_enabled=True), starter)

    starter.assert_awaited_once()
    worker.stop.assert_awaited_once_with()
