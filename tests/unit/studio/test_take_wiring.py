"""How ``init_services`` assembles the shot-take request side and its submitter worker (S4b)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.api.dependencies import common
from src.api.services.studio_takes.request import StudioTakeService
from src.workers.studio_take import StudioTakeWorker
from tests.studio_runs_support import make_settings

pytestmark = pytest.mark.unit


@pytest.fixture
def container(monkeypatch: pytest.MonkeyPatch) -> common.ServiceContainer:
    fresh = common.ServiceContainer()
    fresh.db_manager = MagicMock()
    fresh.event_bus = None
    monkeypatch.setattr(common, "_services", fresh)
    monkeypatch.setattr(common, "get_billing_service", MagicMock)
    return fresh


def test_the_take_service_is_built_per_request_on_the_request_session(
    container: common.ServiceContainer,  # noqa: ARG001 - patches the billing singleton
) -> None:
    session = MagicMock()
    service = common.get_studio_take_service(
        session, make_settings(), MagicMock(), MagicMock(), MagicMock()
    )
    assert isinstance(service, StudioTakeService)


def test_the_service_is_registered_for_injection() -> None:
    assert "studio_take_service" in common.dependencies


async def test_the_worker_is_built_on_the_generation_service_and_started(
    container: common.ServiceContainer, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = AsyncMock()
    monkeypatch.setattr(StudioTakeWorker, "start", start)
    generation = MagicMock()
    settings = make_settings(studio_take_submit_interval_seconds=7)

    worker = await common._start_studio_take_worker(settings, generation, redis_enabled=False)

    assert isinstance(worker, StudioTakeWorker)
    assert worker.name == "studio_take_submitter"
    assert worker.interval_seconds == 7
    start.assert_awaited_once_with()
    assert container.db_manager is not None


async def test_the_worker_needs_the_database(
    container: common.ServiceContainer,
) -> None:
    container.db_manager = None
    with pytest.raises(RuntimeError, match="database"):
        await common._start_studio_take_worker(make_settings(), MagicMock(), redis_enabled=False)
