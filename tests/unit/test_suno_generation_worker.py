"""The generation worker's shell: its stable lease name, the type-only tick failure, the
standalone refusal and where it is started (S2b, prompt §8)."""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from src.api.services.external_accounts import NotConnected, ReauthRequired, ScopeRequired
from src.core.enums import ExternalProvider, SunoGenerationErrorCode
from src.integrations.suno.errors import (
    SunoFeatureNotOnPlan,
    SunoIdempotencyConflict,
    SunoInsufficientCredits,
    SunoRateLimited,
    SunoRequestRefused,
    SunoUnavailable,
    SunoVoiceNotFound,
)
from src.workers import suno_generation as worker_module
from src.workers.suno_generation import (
    WORKER_NAME,
    SunoGenerationTickError,
    SunoGenerationWorker,
)
from tests.unit.helpers import hermetic_settings

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]


def _worker(processor: object) -> SunoGenerationWorker:
    return SunoGenerationWorker(
        processor=processor,  # type: ignore[arg-type]
        interval_seconds=3.0,
        redis_client_factory=MagicMock(),
    )


def test_the_lease_name_is_stable() -> None:
    assert WORKER_NAME == "suno_generation_poller"
    assert _worker(MagicMock()).name == "suno_generation_poller"
    assert _worker(MagicMock()).interval_seconds == 3.0


async def test_a_tick_runs_the_processor_once() -> None:
    processor = MagicMock(tick=AsyncMock())

    await _worker(processor).run_once()

    processor.tick.assert_awaited_once_with()


async def test_a_failed_tick_raises_its_type_only() -> None:
    private = "INSERT ... lyrics: Lanternfish DO-NOT-LOG"
    processor = MagicMock(tick=AsyncMock(side_effect=ValueError(private)))

    with capture_logs() as logs, pytest.raises(SunoGenerationTickError) as caught:
        await _worker(processor).run_once()

    assert str(caught.value) == "ValueError"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    (event,) = [e for e in logs if e["event"] == "suno_generation.tick_failed"]
    assert event["exc_type"] == "ValueError"
    assert "DO-NOT-LOG" not in str(logs)


async def test_the_standalone_process_refuses_to_run_while_generation_is_off() -> None:
    with pytest.raises(SystemExit) as caught:
        await worker_module._run(hermetic_settings(), asyncio.Event())

    assert caught.value.code == 1


def test_the_api_starts_it_only_when_served_with_workers_and_not_opted_out() -> None:
    common = (_ROOT / "src/api/dependencies/common.py").read_text()
    tree = ast.parse(common)
    (condition,) = [
        node.test
        for node in ast.walk(tree)
        if isinstance(node, ast.If) and "_start_suno_generation_worker" in ast.unparse(node.body[0])
    ]
    assert sorted(re.findall(r"[a-z_.]+", ast.unparse(condition))) == sorted(
        [
            "settings.suno_generation_active",
            "and",
            "workers_enabled",
            "and",
            "settings.suno_generation_worker_in_process",
        ]
    )
    shutdown = common[common.index("async def shutdown_services") :]
    # stopped before the Suno stack and the database it uses are closed
    assert shutdown.index("suno_generation_worker.stop") < shutdown.index("close_suno_stack")
    assert "_services.suno_generation_worker,\n" in common  # and its heartbeat is watched


@pytest.mark.parametrize(
    "error",
    [
        SunoUnavailable(),
        SunoRateLimited(),
        SunoInsufficientCredits(),
        SunoFeatureNotOnPlan(),
        SunoVoiceNotFound(),
        SunoRequestRefused("x"),
        SunoIdempotencyConflict(),
        NotConnected(ExternalProvider.SUNO),
        ReauthRequired(ExternalProvider.SUNO),
        ScopeRequired(ExternalProvider.SUNO, "credits:spend"),
    ],
    ids=lambda e: e.code,
)
def test_every_failure_the_worker_can_meet_is_a_listed_error_code(error: Exception) -> None:
    assert SunoGenerationErrorCode(error.code)  # type: ignore[attr-defined]


def test_the_worker_error_codes_are_the_contracts_and_the_list_is_closed() -> None:
    assert {code.value for code in SunoGenerationErrorCode} == {
        "suno_insufficient_credits",
        "suno_feature_not_on_plan",
        "suno_model_not_allowed",
        "suno_voice_not_found",
        "suno_voice_not_ready",
        "suno_request_refused",
        "suno_rate_limited",
        "suno_unavailable",
        "suno_reauth_required",
        "suno_not_connected",
        "suno_scope_required",
        "suno_generation_failed",
        "suno_generation_timeout",
        "internal_error",
    }
