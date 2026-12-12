"""Shared REST and MCP status refusal rules."""

from __future__ import annotations

import pytest

from src.integrations.suno.errors import (
    SunoAccessNotEnabled,
    SunoFeatureNotOnPlan,
    SunoIdempotencyConflict,
    SunoInsufficientCredits,
    SunoInsufficientScope,
    SunoRateLimited,
    SunoRequestRefused,
    SunoSongNotFound,
    SunoUnauthorized,
    SunoUnavailable,
    SunoVoiceNotFound,
)
from src.integrations.suno.refusals import SunoOperation, classify


@pytest.mark.parametrize(
    ("status", "code", "operation", "sent_voice", "error_type"),
    [
        (401, None, SunoOperation.CREATE, False, SunoUnauthorized),
        (403, "insufficient_scope", SunoOperation.CREATE, False, SunoInsufficientScope),
        (429, None, SunoOperation.CREATE, False, SunoRateLimited),
        (500, None, SunoOperation.CREATE, False, SunoUnavailable),
        (402, None, SunoOperation.CREATE, False, SunoInsufficientCredits),
        (409, None, SunoOperation.CREATE, False, SunoIdempotencyConflict),
        (403, "feature_not_on_plan", SunoOperation.CREATE, False, SunoFeatureNotOnPlan),
        (404, None, SunoOperation.CREATE, True, SunoVoiceNotFound),
        (404, None, SunoOperation.CREATE, False, SunoUnavailable),
        (400, "invalid_input", SunoOperation.CREATE, False, SunoRequestRefused),
        (403, None, SunoOperation.ACCOUNT, False, SunoAccessNotEnabled),
        (404, None, SunoOperation.SONG, False, SunoSongNotFound),
    ],
)
def test_shared_classification(
    status: int,
    code: str | None,
    operation: SunoOperation,
    sent_voice: bool,
    error_type: type[Exception],
) -> None:
    error = classify(
        status,
        code=code,
        reason=None,
        retry_after=None,
        operation=operation,
        sent_voice=sent_voice,
    )

    assert isinstance(error, error_type)


def test_rate_limit_retry_after_is_bounded_and_preserved() -> None:
    error = classify(
        429,
        code=None,
        reason=None,
        retry_after="200000",
        operation=SunoOperation.CREATE,
    )

    assert isinstance(error, SunoRateLimited)
    assert error.retry_after == 86_400
