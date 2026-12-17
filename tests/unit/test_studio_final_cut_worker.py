"""The final-cut worker's shell, its wiring, its settings and its publisher (S4c)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from src.api.dependencies import common
from src.api.services.studio_final_cuts.assembler import _AssemblyFailed, _Deadline
from src.api.services.studio_final_cuts.events import StudioFinalCutEvents
from src.api.services.studio_final_cuts.request import StudioFinalCutService
from src.core.enums import StudioFinalCutErrorCode
from src.workers import studio_final_cut as worker_module
from src.workers.studio_final_cut import (
    WORKER_NAME,
    StudioFinalCutTickError,
    StudioFinalCutWorker,
)
from tests.studio_runs_support import make_settings
from tests.unit.helpers import hermetic_settings

pytestmark = pytest.mark.unit


def _worker(assembler: object, *, drain_timeout_seconds: float = 30.0) -> StudioFinalCutWorker:
    return StudioFinalCutWorker(
        assembler=assembler,  # type: ignore[arg-type]
        interval_seconds=5.0,
        redis_client_factory=MagicMock(),
        drain_timeout_seconds=drain_timeout_seconds,
    )


class _Assembler:
    """A claim queue and an assembly that waits until it is released."""

    def __init__(self, *cuts: object) -> None:
        self.queue = list(cuts)
        self.claims = 0
        self.started: list[object] = []
        self.finished: list[object] = []
        self.release = asyncio.Event()

    async def claim(self) -> object | None:
        self.claims += 1
        return self.queue.pop(0) if self.queue else None

    async def assemble(self, cut: object) -> None:
        self.started.append(cut)
        await self.release.wait()
        self.finished.append(cut)


def test_the_lease_name_is_stable() -> None:
    assert WORKER_NAME == "studio_final_cut_assembler"
    assert _worker(MagicMock()).name == "studio_final_cut_assembler"


async def test_a_tick_returns_at_once_and_one_cut_is_assembled_at_a_time() -> None:
    first, second = MagicMock(id=uuid4()), MagicMock(id=uuid4())
    assembler = _Assembler(first, second)
    worker = _worker(assembler)

    await worker.run_once()  # claims, starts and returns while the assembly runs
    await asyncio.sleep(0)
    await worker.run_once()  # busy: nothing more is claimed

    assert (assembler.claims, assembler.started, worker.is_assembling) == (1, [first], True)
    assembler.release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert not worker.is_assembling
    await worker.run_once()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert assembler.finished == [first, second]


async def test_an_empty_queue_starts_nothing() -> None:
    worker = _worker(_Assembler())

    await worker.run_once()

    assert not worker.is_assembling


async def test_a_failed_tick_raises_its_type_only() -> None:
    private = "UPDATE studio_final_cuts ... DO-NOT-LOG"
    assembler = MagicMock(claim=AsyncMock(side_effect=ValueError(private)))

    with capture_logs() as logs, pytest.raises(StudioFinalCutTickError) as caught:
        await _worker(assembler).run_once()

    assert str(caught.value) == "ValueError"
    assert caught.value.__cause__ is None
    (event,) = [e for e in logs if e["event"] == "studio.final_cut.tick_failed"]
    assert event["exc_type"] == "ValueError"
    assert "DO-NOT-LOG" not in str(logs)


async def test_an_assembly_that_raises_is_logged_by_type() -> None:
    assembler = MagicMock(
        claim=AsyncMock(return_value=MagicMock(id=uuid4())),
        assemble=AsyncMock(side_effect=ConnectionError("DO-NOT-LOG")),
    )
    worker = _worker(assembler)

    with capture_logs() as logs:
        await worker.run_once()
        for _ in range(3):
            await asyncio.sleep(0)

    (event,) = [e for e in logs if e["event"] == "studio.final_cut.job_failed"]
    assert event["exc_type"] == "ConnectionError"
    assert "DO-NOT-LOG" not in str(logs)


async def test_stop_waits_for_the_assembly() -> None:
    assembler = _Assembler(MagicMock(id=uuid4()))
    worker = _worker(assembler, drain_timeout_seconds=5.0)
    await worker.run_once()
    await asyncio.sleep(0)

    stopping = asyncio.create_task(worker.stop())
    await asyncio.sleep(0)
    assert not stopping.done()
    assembler.release.set()
    await stopping

    assert len(assembler.finished) == 1


async def test_stop_cancels_an_assembly_past_the_drain_budget() -> None:
    assembler = _Assembler(MagicMock(id=uuid4()))
    worker = _worker(assembler, drain_timeout_seconds=0.01)
    await worker.run_once()
    await asyncio.sleep(0)

    await worker.stop()

    assert (worker.is_assembling, assembler.finished) == (False, [])


async def test_stop_without_an_assembly_is_quiet() -> None:
    await _worker(_Assembler()).stop()


# -- the publisher ---------------------------------------------------------------------------------


async def test_publishing_never_raises() -> None:
    bus = MagicMock(publish=AsyncMock(side_effect=ConnectionError("redis is down")))
    cut = MagicMock(
        id=uuid4(), audio_version_id=uuid4(), status="queued", error_code=None, video_upload_id=None
    )

    with capture_logs() as logs:
        await StudioFinalCutEvents(bus).cut_updated(cut)

    assert [e["event"] for e in logs] == ["studio.final_cut.event_publish_failed"]


async def test_without_a_bus_nothing_is_published() -> None:
    events = StudioFinalCutEvents(None)

    await events.cut_updated(MagicMock())
    await events.balance_changed(MagicMock())


# -- settings --------------------------------------------------------------------------------------


def test_the_lease_must_cover_the_deadline_and_store_budget() -> None:
    with pytest.raises(ValidationError, match="studio_final_cut_lease_seconds"):
        hermetic_settings(
            studio_final_cut_deadline_seconds=600,
            studio_final_cut_store_seconds=300,
            studio_final_cut_lease_seconds=899,
        )
    enough = hermetic_settings(
        studio_final_cut_deadline_seconds=600,
        studio_final_cut_store_seconds=300,
        studio_final_cut_lease_seconds=900,
    )
    assert enough.studio_final_cut_max_bytes == 600 * 1024 * 1024
    defaults = hermetic_settings()
    assert (
        defaults.studio_final_cut_deadline_seconds,
        defaults.studio_final_cut_store_seconds,
        defaults.studio_final_cut_lease_seconds,
    ) == (1200, 300, 1500)


async def test_assembly_deadline_remaining_decreases_and_never_exceeds_the_budget() -> None:
    loop = asyncio.get_running_loop()
    deadline = _Deadline.after(0.5)

    before = loop.time()
    first = deadline.remaining()
    assert first <= deadline.at - before
    await asyncio.sleep(0.02)
    before_second = loop.time()
    second = deadline.remaining()

    assert 0 < second < first
    assert second <= deadline.at - before_second


async def test_assembly_deadline_raises_at_or_after_its_time() -> None:
    deadline = _Deadline(at=asyncio.get_running_loop().time() - 0.01)

    with pytest.raises(_AssemblyFailed) as caught:
        deadline.remaining()

    assert caught.value.code is StudioFinalCutErrorCode.ASSEMBLY_TIMEOUT


# -- wiring ----------------------------------------------------------------------------------------


@pytest.fixture
def container(monkeypatch: pytest.MonkeyPatch) -> common.ServiceContainer:
    fresh = common.ServiceContainer()
    fresh.db_manager = MagicMock()
    fresh.event_bus = None
    monkeypatch.setattr(common, "_services", fresh)
    monkeypatch.setattr(common, "get_billing_service", MagicMock)
    return fresh


def test_the_service_is_built_per_request_and_registered(
    container: common.ServiceContainer,  # noqa: ARG001 - patches the billing singleton
) -> None:
    service = common.get_studio_final_cut_service(MagicMock(), make_settings())

    assert isinstance(service, StudioFinalCutService)
    assert "studio_final_cut_service" in common.dependencies


async def test_the_worker_is_built_on_the_storage_and_started(
    container: common.ServiceContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = AsyncMock()
    monkeypatch.setattr(StudioFinalCutWorker, "start", start)
    settings = make_settings(studio_final_cut_interval_seconds=7)

    worker = await common._start_studio_final_cut_worker(settings, MagicMock(), redis_enabled=False)

    assert (worker.name, worker.interval_seconds) == ("studio_final_cut_assembler", 7)
    start.assert_awaited_once_with()
    assert container.db_manager is not None


async def test_the_worker_needs_the_database(container: common.ServiceContainer) -> None:
    container.db_manager = None

    with pytest.raises(RuntimeError, match="database"):
        await common._start_studio_final_cut_worker(
            make_settings(), MagicMock(), redis_enabled=False
        )


# -- the standalone process --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [{"studio_enabled": False}, {"studio_enabled": True, "r2_account_id": ""}],
)
async def test_the_standalone_process_needs_the_studio_and_r2(
    overrides: dict[str, object],
) -> None:
    with pytest.raises(SystemExit) as caught:
        await worker_module._run(hermetic_settings(**overrides), asyncio.Event())

    assert caught.value.code == 1


async def test_the_standalone_process_builds_runs_and_tears_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    closed: list[str] = []

    def closer(name: str) -> AsyncMock:
        async def close() -> None:
            closed.append(name)

        return AsyncMock(side_effect=close)

    database = MagicMock(session_factory=MagicMock(), close=closer("database"))
    storage = MagicMock(close=closer("storage"))
    started: list[StudioFinalCutWorker] = []

    async def start(self: StudioFinalCutWorker) -> None:
        started.append(self)

    async def stop(self: StudioFinalCutWorker) -> None:  # noqa: ARG001
        closed.append("worker")

    monkeypatch.setattr("src.db.init_db", MagicMock(return_value=database))
    monkeypatch.setattr(
        "src.api.services.storage.R2StorageService", MagicMock(return_value=storage)
    )
    monkeypatch.setattr(StudioFinalCutWorker, "start", start)
    monkeypatch.setattr(StudioFinalCutWorker, "stop", stop)
    settings = hermetic_settings(
        studio_enabled=True,
        r2_account_id="a",
        r2_access_key_id="k",
        r2_secret_access_key="s",
    )
    shutdown = asyncio.Event()
    shutdown.set()

    await worker_module._run(settings, shutdown)

    assert len(started) == 1
    assert closed == ["worker", "storage", "database"]
