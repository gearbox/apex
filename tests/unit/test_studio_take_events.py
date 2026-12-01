"""``studio.take.updated``: ids, a status and a code only, and never a failure for the caller."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from src.api.schemas.events import EventType, StudioTakeUpdatedPayload
from src.api.services.studio_takes.events import StudioTakeEvents

pytestmark = pytest.mark.unit


def _take(**changes: object) -> SimpleNamespace:
    base = {
        "id": uuid4(),
        "user_id": uuid4(),
        "audio_version_id": uuid4(),
        "shot_id": uuid4(),
        "status": "submitted",
        "job_id": uuid4(),
        "error_code": None,
        "prompt": "PRIVATE-PROMPT",
    }
    return SimpleNamespace(**{**base, **changes})


async def test_a_take_update_goes_to_its_owner_with_ids_and_a_status_only() -> None:
    bus = AsyncMock()
    take = _take()

    await StudioTakeEvents(bus).take_updated(take)  # type: ignore[arg-type]

    bus.publish.assert_awaited_once()
    call = bus.publish.await_args
    assert call.kwargs["user_id"] == take.user_id
    assert call.kwargs["event_type"] is EventType.STUDIO_TAKE_UPDATED
    payload = call.kwargs["payload"]
    assert isinstance(payload, StudioTakeUpdatedPayload)
    assert (payload.take_id, payload.status, payload.job_id) == (take.id, "submitted", take.job_id)
    assert "PRIVATE-PROMPT" not in repr(payload)


async def test_a_failed_take_carries_its_code() -> None:
    bus = AsyncMock()
    take = _take(status="failed", job_id=None, error_code="submit_timeout")
    await StudioTakeEvents(bus).take_updated(take)  # type: ignore[arg-type]
    payload = bus.publish.await_args.kwargs["payload"]
    assert (payload.status, payload.job_id, payload.error_code) == (
        "failed",
        None,
        "submit_timeout",
    )


async def test_without_a_bus_nothing_happens() -> None:
    await StudioTakeEvents(None).take_updated(_take())  # type: ignore[arg-type]


async def test_a_publish_failure_is_swallowed_and_logged_without_the_prompt() -> None:
    bus = AsyncMock()
    bus.publish.side_effect = ConnectionError("redis is down PRIVATE-PROMPT")
    take = _take()

    with capture_logs() as logs:
        await StudioTakeEvents(bus).take_updated(take)  # type: ignore[arg-type]

    (event,) = [e for e in logs if e["event"] == "studio.take.event_publish_failed"]
    assert event["take_id"] == str(take.id)
    assert "PRIVATE-PROMPT" not in repr(logs)
