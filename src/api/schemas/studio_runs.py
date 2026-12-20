"""Request / response DTOs for studio planner runs (``docs/contracts/studio-contract.md`` §11).

The request Structs live in ``src/studio/run_requests.py`` (the planner reads them and may not
import this layer) and are re-exported here for the routes.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import msgspec

from src.core.enums import (
    StudioRunKind,
    StudioRunStage,
    StudioRunStatus,
)
from src.studio.run_requests import (
    LyricsRunRequest,
    PlanRunRequest,
    PromoRunRequest,
    ReviseLyricsRunRequest,
    RunRequest,
    ShotPromptRunRequest,
    StoryboardRunRequest,
)

__all__ = [
    "LyricsRunRequest",
    "PlanRunRequest",
    "PromoResultOut",
    "PromoRunRequest",
    "ReviseLyricsRunRequest",
    "RunOut",
    "RunRequest",
    "RunWarningOut",
    "ShotPromptRunRequest",
    "StoryboardRunRequest",
]


class RunWarningOut(msgspec.Struct, kw_only=True):
    """A non-fatal note about a succeeded run: a stable ``code`` and, where it applies, a ``path``
    and a ``count``. Codes, paths and numbers only - never text."""

    code: str
    path: str | None = None
    count: int | None = None


class PromoResultOut(msgspec.Struct, forbid_unknown_fields=True, kw_only=True):
    """The requested caption and/or story suggestion on a succeeded promo run."""

    caption: str | None
    story: str | None


class RunOut(msgspec.Struct, kw_only=True):
    """A run. Never the request text, the context snapshot, the prompts or token counts."""

    id: UUID
    track_id: UUID
    kind: StudioRunKind
    status: StudioRunStatus
    stage: StudioRunStage | None
    revision: int
    """Strictly increases with every status or stage change (see ``studio.run.updated``)."""
    price_tokens: int
    model_key: str
    result_plan_version_id: UUID | None
    result_lyrics_version_id: UUID | None
    result_storyboard_id: UUID | None
    result_text: str | None
    """The rewritten prompt of a succeeded ``shot_prompt`` run (<= 4,096 characters, the owner's
    own text); ``null`` for every other kind and for a run that did not succeed."""
    result_promo: PromoResultOut | None
    """The caption/story suggestion of a succeeded ``promo`` run; null for other states/kinds."""
    cast_member_ids_used: list[UUID]
    warnings: list[RunWarningOut]
    memory_ids_used: list[UUID]
    """Artist memories the run used, in prompt order: ids only, never their text. Empty until the
    run starts (the selection is made when a worker claims it) and for a run without memories."""
    error_code: str | None
    error_detail: dict[str, Any] | None
    """Issue paths and codes (``{"issues": [{"path", "code"}]}``), or, for ``content_policy_refused``,
    the memories the model named as the cause (``{"memory_ids": [...]}``, best-effort and in prompt
    order) - ids only, never model or user text."""
    llm_calls: int
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
