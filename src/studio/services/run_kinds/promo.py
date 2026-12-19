"""Worker handler for promo runs; it saves suggestions on the run without editing the track."""

from __future__ import annotations

from typing import TYPE_CHECKING

from msgspec.structs import replace

from src.core.enums import StudioDocumentKind, StudioRunKind
from src.db.repositories.studio import StudioTrackRepository
from src.studio.planner.errors import PlannerStateError
from src.studio.planner.graphs.promo import PromoDeps, compile_promo_graph, run_promo_graph
from src.studio.planner.outcome import PromoReady
from src.studio.promo.context import PromoSnapshot
from src.studio.promo.prompts.promo_v1 import PROMPT_VERSION
from src.studio.run_requests import PromoRunInputs, PromoRunRequest
from src.studio.services.mappers import decode_lyrics, decode_plan
from src.studio.services.run_kinds.base import (
    LoadedRun,
    SavedRun,
    WorkingDocuments,
    decode_request_as,
    load_input_version,
    require_inputs,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.studio import StudioRun
    from src.llm.port import StructuredLlmPort
    from src.studio.planner.context import RunContextSnapshot
    from src.studio.planner.outcome import RunOutcome
    from src.studio.run_requests import RunRequest
    from src.studio.services.run_kinds.base import ClaimedRun, StageCallback

__all__ = ["PromoHandler"]


class PromoHandler:
    """The worker side of ``promo`` runs."""

    kind = StudioRunKind.PROMO
    prompt_version = PROMPT_VERSION

    def __init__(self) -> None:
        self._graph = compile_promo_graph()

    def decode_request(self, stored: Mapping[str, object]) -> RunRequest:
        return decode_request_as(stored, PromoRunRequest)

    async def load(
        self,
        session: AsyncSession,
        run: StudioRun,
        request: RunRequest,
        context: RunContextSnapshot,
    ) -> LoadedRun:
        inputs = require_inputs(run)
        if not isinstance(inputs, PromoRunInputs) or not isinstance(request, PromoRunRequest):
            raise PlannerStateError("the promo run was given another kind's run")

        plan = None
        if inputs.plan_version_id is not None:
            plan = decode_plan(
                await load_input_version(
                    session, run, inputs.plan_version_id, StudioDocumentKind.PLAN
                )
            )
        lyrics = None
        if inputs.lyrics_version_id is not None:
            if plan is None:
                raise PlannerStateError("the promo lyrics input has no plan")
            lyrics = decode_lyrics(
                await load_input_version(
                    session, run, inputs.lyrics_version_id, StudioDocumentKind.LYRICS
                )
            )

        track = await StudioTrackRepository(session).get(
            run.track_id, user_id=run.user_id, product_id=run.product_id
        )
        if track is None:
            raise PlannerStateError("the promo track is missing")
        snapshot = PromoSnapshot(
            fields=request.fields,
            language=inputs.language,
            plan=plan,
            lyrics=lyrics,
            current_caption=(
                (request.current_caption or track.caption) if "caption" in request.fields else None
            ),
            current_story=(
                (request.current_story or track.story) if "story" in request.fields else None
            ),
            instruction=request.instruction,
        )
        return LoadedRun(
            context=replace(context, promo=snapshot),
            inputs=inputs,
            documents=WorkingDocuments(plan=plan, lyrics=lyrics),
        )

    async def run(
        self, claimed: ClaimedRun, *, llm: StructuredLlmPort, on_stage: StageCallback
    ) -> RunOutcome:
        return await run_promo_graph(self._graph, claimed.context, PromoDeps(llm, on_stage))

    async def save(
        self,
        session: AsyncSession,  # noqa: ARG002 - suggestion is persisted by finish_succeeded
        claimed: ClaimedRun,  # noqa: ARG002
        outcome: RunOutcome,
    ) -> SavedRun:
        """Store the suggestion on the run row; the track itself is never edited."""
        if not isinstance(outcome, PromoReady):
            raise PlannerStateError("the promo run was asked to save another outcome")
        return SavedRun(result_promo={"caption": outcome.caption, "story": outcome.story})
