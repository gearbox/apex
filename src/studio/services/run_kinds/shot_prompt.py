"""``shot_prompt``: the "AI" button of a take (S4b-11), the worker side.

Reads one shot of a storyboard - its style, scene, description, camera, cast (names, appearance,
look names, and the image names the base prompt gives them) and the lyric lines sung during it -
and asks the model for a better video prompt. The result is **text** on the run
(``result_text``); no version and no take is written, and nothing is sent to the video model: the
user reads it and sends it as a take's prompt with ``prompt_source = "ai"``.

Logs carry ids, counts and codes only - never the shot's text or the rewrite.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, TypedDict

from msgspec.structs import replace

from src.core.enums import StudioDocumentKind, StudioRunKind
from src.db.repositories.studio_cast import StudioCastLookRepository
from src.db.repositories.studio_storyboard import StudioStoryboardRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.director.context import ShotCastLine, ShotLyricLine, ShotPromptSnapshot
from src.studio.director.prompts.shot_prompt_v1 import PROMPT_VERSION
from src.studio.planner.errors import PlannerStateError
from src.studio.planner.graphs.shot_prompt import (
    ShotPromptDeps,
    compile_shot_prompt_graph,
    run_shot_prompt_graph,
)
from src.studio.planner.outcome import ShotPromptReady
from src.studio.run_requests import ShotPromptRunInputs, ShotPromptRunRequest
from src.studio.services.mappers import decode_lyrics
from src.studio.services.run_kinds.base import (
    LoadedRun,
    SavedRun,
    WorkingDocuments,
    decode_request_as,
    load_input_version,
    require_inputs,
)
from src.studio.services.storyboard import require_complete_timeline
from src.studio.services.take_cast import load_cast_render_info
from src.studio.storyboard import decode_stored_storyboard
from src.studio.takes import compose_shot_prompt, find_shot, image_name, pick_references
from src.studio.timeline import decode_stored_timeline

if TYPE_CHECKING:
    from collections.abc import Mapping
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.studio import StudioRun
    from src.llm.port import StructuredLlmPort
    from src.studio.documents import LyricsDocument
    from src.studio.planner.context import RunContextSnapshot
    from src.studio.planner.outcome import RunOutcome
    from src.studio.run_requests import RunRequest
    from src.studio.services.run_kinds.base import ClaimedRun, StageCallback
    from src.studio.timeline import TimelineDocument

__all__ = ["ShotPromptHandler"]

MAX_LYRIC_LINES: Final = 12
"""Most lyric lines shown for one shot (a shot is at most 30 s long)."""


class _Owner(TypedDict):
    user_id: UUID
    product_id: str


def _lyrics_during(
    lyrics: LyricsDocument | None, timeline: TimelineDocument, start_ms: int, end_ms: int
) -> tuple[ShotLyricLine, ...]:
    """The timed lyric lines that overlap ``[start_ms, end_ms)``, in time order."""
    if lyrics is None:
        return ()
    lines = {section.section_id: section.lines for section in lyrics.sections}
    overlapping = sorted(
        (span for span in timeline.lines if span.start_ms < end_ms and span.end_ms > start_ms),
        key=lambda span: (span.start_ms, span.end_ms),
    )
    return tuple(
        ShotLyricLine(
            text=lines[span.section_id][span.line_index].text,
            start_ms=span.start_ms,
            end_ms=span.end_ms,
        )
        for span in overlapping[:MAX_LYRIC_LINES]
    )


class ShotPromptHandler:
    """The worker side of ``shot_prompt`` runs."""

    kind = StudioRunKind.SHOT_PROMPT
    prompt_version = PROMPT_VERSION

    def __init__(self) -> None:
        self._graph = compile_shot_prompt_graph()

    def decode_request(self, stored: Mapping[str, object]) -> RunRequest:
        return decode_request_as(stored, ShotPromptRunRequest)

    async def load(
        self,
        session: AsyncSession,
        run: StudioRun,
        request: RunRequest,
        context: RunContextSnapshot,
    ) -> LoadedRun:
        inputs = require_inputs(run)
        if not isinstance(inputs, ShotPromptRunInputs) or not isinstance(
            request, ShotPromptRunRequest
        ):
            raise PlannerStateError("the shot-prompt run was given another kind's run")
        owner: _Owner = {"user_id": run.user_id, "product_id": run.product_id}
        found = await StudioStoryboardRepository(session).get(inputs.storyboard_id, **owner)
        if found is None:
            raise PlannerStateError("the shot-prompt storyboard input is missing")
        row = found[0]
        document = decode_stored_storyboard(row.schema_version, row.content)
        located = find_shot(document, inputs.shot_id)
        if located is None:
            raise PlannerStateError("the shot-prompt shot input is missing")
        scene, shot = located

        # Cast that was deleted since is simply left out here: the run only reads, and a render
        # will say so (cast_member_not_found) when the user sends the take.
        info = await load_cast_render_info(
            session, {item.cast_member_id for item in shot.cast}, **owner
        )
        shot = replace(shot, cast=tuple(item for item in shot.cast if item.cast_member_id in info))
        plans = pick_references(shot, info)
        template = compose_shot_prompt(document, scene, shot, plans)
        look_names = {
            look.id: look.name
            for look in await StudioCastLookRepository(session).list_for_members(
                info.keys(), **owner
            )
        }
        look_of = {item.cast_member_id: item.look_id for item in shot.cast}

        def look_name(member_id: UUID) -> str | None:
            look_id = look_of[member_id]
            return look_names.get(look_id) if look_id is not None else None

        cast = tuple(
            ShotCastLine(
                name=plan.name,
                appearance=plan.appearance,
                look=look_name(plan.member_id),
                images=image_name(plan),
            )
            for plan in plans
        )

        audio = await StudioTrackAudioRepository(session).get_on_track(
            inputs.audio_version_id, run.track_id, **owner
        )
        if audio is None:
            raise PlannerStateError("the shot-prompt audio input is missing")
        timeline_row = await require_complete_timeline(session, row.timeline_id, audio.id, **owner)
        timeline = decode_stored_timeline(timeline_row.schema_version, timeline_row.content)
        lyrics = None
        if audio.lyrics_version_id is not None:
            lyrics = decode_lyrics(
                await load_input_version(
                    session, run, audio.lyrics_version_id, StudioDocumentKind.LYRICS
                )
            )

        snapshot = replace(
            context,
            shot_prompt=ShotPromptSnapshot(
                storyboard_id=row.id,
                shot_id=shot.id,
                aspect_ratio=document.aspect_ratio,
                style=document.style,
                scene_title=scene.title,
                setting=scene.setting,
                description=shot.description,
                camera=shot.camera,
                start_ms=shot.start_ms,
                end_ms=shot.end_ms,
                cast=cast,
                lyrics=_lyrics_during(lyrics, timeline, shot.start_ms, shot.end_ms),
                template=template,
                current=request.current_prompt,
                instruction=request.instruction,
            ),
        )
        return LoadedRun(snapshot, inputs, WorkingDocuments())

    async def run(
        self, claimed: ClaimedRun, *, llm: StructuredLlmPort, on_stage: StageCallback
    ) -> RunOutcome:
        return await run_shot_prompt_graph(
            self._graph, claimed.context, ShotPromptDeps(llm, on_stage)
        )

    async def save(
        self,
        session: AsyncSession,  # noqa: ARG002 - nothing is written but the run row itself
        claimed: ClaimedRun,  # noqa: ARG002
        outcome: RunOutcome,
    ) -> SavedRun:
        """Nothing but the text: the run row is the result (no version, no take)."""
        if not isinstance(outcome, ShotPromptReady):
            raise PlannerStateError("the shot-prompt run was asked to save another outcome")
        return SavedRun(result_text=outcome.prompt)
