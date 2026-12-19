"""Run DTO mapping exposes promo results only after a successful promo run."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import pytest

from src.core.enums import StudioRunKind, StudioRunStatus
from src.studio.services.mappers import run_out

if TYPE_CHECKING:
    from src.db.models.studio import StudioRun

pytestmark = pytest.mark.unit


def _row(
    *,
    kind: StudioRunKind,
    status: StudioRunStatus,
    result_promo: dict[str, str | None] | None,
) -> StudioRun:
    now = datetime.now(UTC)
    return cast(
        "StudioRun",
        SimpleNamespace(
            id=uuid4(),
            track_id=uuid4(),
            kind=kind.value,
            status=status.value,
            stage=None,
            revision=1,
            price_tokens=1,
            model_key="test",
            result_plan_version_id=None,
            result_lyrics_version_id=None,
            result_storyboard_id=None,
            result_text=None,
            result_promo=result_promo,
            context_snapshot=None,
            warnings=[],
            error_code=None,
            error_detail=None,
            llm_calls=1,
            created_at=now,
            started_at=None,
            finished_at=None,
        ),
    )


@pytest.mark.parametrize(
    "kind", [kind for kind in StudioRunKind if kind is not StudioRunKind.PROMO]
)
def test_non_promo_runs_never_expose_a_promo_result(kind: StudioRunKind) -> None:
    result = run_out(
        _row(
            kind=kind,
            status=StudioRunStatus.SUCCEEDED,
            result_promo={"caption": "hidden", "story": None},
        )
    )

    assert result.result_promo is None


def test_non_succeeded_promo_runs_never_expose_a_result() -> None:
    result = run_out(
        _row(
            kind=StudioRunKind.PROMO,
            status=StudioRunStatus.FAILED,
            result_promo={"caption": "hidden", "story": None},
        )
    )

    assert result.result_promo is None


def test_succeeded_promo_maps_both_nullable_fields() -> None:
    result = run_out(
        _row(
            kind=StudioRunKind.PROMO,
            status=StudioRunStatus.SUCCEEDED,
            result_promo={"caption": "A suggestion", "story": None},
        )
    )

    assert result.result_promo is not None
    assert result.result_promo.caption == "A suggestion"
    assert result.result_promo.story is None
