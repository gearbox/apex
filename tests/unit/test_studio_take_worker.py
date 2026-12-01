"""The take worker's shell: its stable lease name, the type-only tick failure, the standalone
refusal, and how the submitter reads a refusal of the generation path (S4b-5)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from src.api.services.billing_errors import InsufficientBalanceError, PriceNotFoundError
from src.api.services.generation.provider_failures import (
    ProviderFailure,
    ProviderFailureKind,
    ProviderSubmissionFailedError,
)
from src.api.services.generation.rate_limiter import RateLimitExceededError
from src.api.services.generation.service import (
    GenerationError,
    ModelDisabledError,
    ModelNotAllowedError,
    ProviderUnavailableError,
    UnsupportedGenerationParameterError,
)
from src.api.services.generation.source_media import SourceMediaValidationError
from src.api.services.studio_takes import submitter as submitter_module
from src.api.services.studio_takes.submitter import _Permanent, _Throttled
from src.core.enums import ModelType, Provider, StudioTakeErrorCode
from src.workers import studio_take as worker_module
from src.workers.studio_take import WORKER_NAME, StudioTakeTickError, StudioTakeWorker
from tests.unit.helpers import hermetic_settings

pytestmark = pytest.mark.unit


def _worker(submitter: object) -> StudioTakeWorker:
    return StudioTakeWorker(
        submitter=submitter,  # type: ignore[arg-type]
        interval_seconds=3.0,
        redis_client_factory=MagicMock(),
    )


def test_the_lease_name_is_stable() -> None:
    assert WORKER_NAME == "studio_take_submitter"
    assert _worker(MagicMock()).name == "studio_take_submitter"
    assert _worker(MagicMock()).interval_seconds == 3.0


async def test_a_tick_runs_the_submitter_once() -> None:
    submitter = MagicMock(tick=AsyncMock(return_value=0))

    await _worker(submitter).run_once()

    submitter.tick.assert_awaited_once_with()


async def test_a_failed_tick_raises_its_type_only() -> None:
    private = "INSERT ... prompt: A heron DO-NOT-LOG"
    submitter = MagicMock(tick=AsyncMock(side_effect=ValueError(private)))

    with capture_logs() as logs, pytest.raises(StudioTakeTickError) as caught:
        await _worker(submitter).run_once()

    assert str(caught.value) == "ValueError"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__
    (event,) = [e for e in logs if e["event"] == "studio_take.tick_failed"]
    assert event["exc_type"] == "ValueError"
    assert "DO-NOT-LOG" not in str(logs)


async def test_the_standalone_process_refuses_to_run_while_the_studio_is_off() -> None:
    with pytest.raises(SystemExit) as caught:
        await worker_module._run(hermetic_settings(), asyncio.Event())

    assert caught.value.code == 1


# -- how a refusal of the generation path reads ----------------------------------------------------


def _failed(kind: ProviderFailureKind) -> ProviderSubmissionFailedError:
    return ProviderSubmissionFailedError(
        failure=ProviderFailure(kind=kind, provider=Provider.ALIBABA, sanitized_message="x"),
        job_id=MagicMock(),
        balance_event=None,
    )


@pytest.mark.parametrize(
    "exc",
    [
        RateLimitExceededError(ModelType.WAN_3_VIDEO, 5),
        _failed(ProviderFailureKind.RATE_LIMITED),
    ],
)
def test_a_throttle_is_not_a_failure(exc: Exception) -> None:
    assert isinstance(submitter_module._classify(exc), _Throttled)


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (InsufficientBalanceError(balance=1, required=5), StudioTakeErrorCode.INSUFFICIENT_TOKENS),
        (ModelNotAllowedError("x"), StudioTakeErrorCode.MODEL_NOT_ALLOWED),
        (ModelDisabledError("x"), StudioTakeErrorCode.MODEL_NOT_ALLOWED),
        (ProviderUnavailableError("x"), StudioTakeErrorCode.MODEL_NOT_ALLOWED),
        (PriceNotFoundError("x"), StudioTakeErrorCode.MODEL_NOT_ALLOWED),
        (SourceMediaValidationError("x"), StudioTakeErrorCode.REFERENCE_MISSING),
        (UnsupportedGenerationParameterError(["audio"]), StudioTakeErrorCode.INVALID_REQUEST),
        (ValueError("x"), StudioTakeErrorCode.INVALID_REQUEST),
        (_failed(ProviderFailureKind.INVALID_REQUEST), StudioTakeErrorCode.INVALID_REQUEST),
        (_failed(ProviderFailureKind.MODERATION_REJECTED), StudioTakeErrorCode.INVALID_REQUEST),
    ],
)
def test_a_permanent_refusal_fails_the_take_with_its_code(
    exc: Exception, code: StudioTakeErrorCode
) -> None:
    outcome = submitter_module._classify(exc)
    assert isinstance(outcome, _Permanent)
    assert outcome.code is code


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("boom"),
        GenerationError("An internal error occurred."),
        _failed(ProviderFailureKind.PROVIDER_UNAVAILABLE),
        _failed(ProviderFailureKind.TIMEOUT),
        _failed(ProviderFailureKind.UNKNOWN),
    ],
)
def test_anything_else_is_unexpected_and_retried(exc: Exception) -> None:
    assert submitter_module._classify(exc) is None
