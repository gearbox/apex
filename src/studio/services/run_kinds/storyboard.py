"""The worker side of the director run. Resolves text-only context and saves a version."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Final, TypedDict

from msgspec.structs import replace

from src.api.schemas.studio_storyboards import StoryboardCreate
from src.core.enums import (
    AudioAnalysisSource,
    StudioDocumentKind,
    StudioRunKind,
    StudioStoryboardOrigin,
)
from src.db.repositories.library_audio_analysis import analysis_content
from src.db.repositories.studio_audio_analysis import read_audio_analysis
from src.db.repositories.studio_cast import (
    StudioCastLookRepository,
    StudioCastMemberRepository,
    StudioCastReferenceRepository,
)
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.director.context import (
    AnalysisSummary,
    CastLookSnapshot,
    CastSnapshot,
    DirectorSnapshot,
    TimedLyricSnapshot,
)
from src.studio.director.cuts import prepare_cut_menu
from src.studio.director.prompts.storyboard_v1 import PROMPT_VERSION
from src.studio.errors import StoryboardNotFound
from src.studio.planner.errors import PlannerStateError
from src.studio.planner.graphs.storyboard import (
    DirectorDeps,
    compile_director_graph,
    run_director_graph,
)
from src.studio.planner.outcome import RunWarning, StoryboardReady
from src.studio.planner.prompts.blocks import clean
from src.studio.run_requests import StoryboardRunInputs, StoryboardRunRequest
from src.studio.services.mappers import decode_lyrics, decode_plan
from src.studio.services.run_kinds.base import (
    WARNING_PARENT_VERSION_REPLACED,
    LoadedRun,
    SavedRun,
    WorkingDocuments,
    decode_request_as,
    load_input_version,
    require_inputs,
)
from src.studio.services.storyboard import StoryboardService, require_complete_timeline
from src.studio.timeline import decode_stored_timeline

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.studio import StudioRun
    from src.llm.port import StructuredLlmPort
    from src.studio.documents import LyricsDocument, PlanDocument
    from src.studio.planner.context import RunContextSnapshot
    from src.studio.planner.outcome import RunOutcome
    from src.studio.run_requests import RunRequest
    from src.studio.services.run_kinds.base import ClaimedRun, StageCallback
    from src.studio.services.storyboard import CreatedStoryboard
    from src.studio.timeline import TimelineDocument

CAST_MEMBER_UNAVAILABLE: Final = "cast_member_unavailable"
"""Run warning: chosen cast members were deleted before the result was saved."""
CAST_LOOK_UNAVAILABLE: Final = "cast_look_unavailable"
"""Run warning: looks the director used were deleted before the result was saved."""
CUT_MENU_THINNED: Final = "cut_menu_thinned"


class _Owner(TypedDict):
    user_id: UUID
    product_id: str


async def _cast_snapshot(
    session: AsyncSession, ids: tuple[UUID, ...], owner: _Owner
) -> tuple[CastSnapshot, ...]:
    members = {
        member.id: member
        for member in await StudioCastMemberRepository(session).get_many(ids, **owner)
    }
    found = tuple(member_id for member_id in ids if member_id in members)
    looks = StudioCastLookRepository(session)
    labels = defaultdict(list)
    ref_by_id = {}
    for ref in await StudioCastReferenceRepository(session).list_for_members(found, **owner):
        labels[ref.cast_member_id].append(ref.label)
        ref_by_id[ref.id] = ref.label
    all_looks = await looks.list_for_members(found, **owner)
    links = await looks.links_for_looks([look.id for look in all_looks])
    looks_by_member: defaultdict[UUID, list[CastLookSnapshot]] = defaultdict(list)
    member_keys = {member_id: f"m{index}" for index, member_id in enumerate(found, 1)}
    for look in all_looks:
        group = looks_by_member[look.cast_member_id]
        group.append(
            CastLookSnapshot(
                id=look.id,
                key=f"{member_keys[look.cast_member_id]}.l{len(group) + 1}",
                name=look.name,
                reference_labels=tuple(
                    ref_by_id[ref] for ref in links.get(look.id, ()) if ref in ref_by_id
                ),
            )
        )
    return tuple(
        CastSnapshot(
            id=member_id,
            key=member_keys[member_id],
            name=members[member_id].name,
            description=members[member_id].description,
            appearance=members[member_id].appearance,
            looks=tuple(looks_by_member[member_id]),
            reference_labels=tuple(labels[member_id]),
        )
        for member_id in found
    )


def _plan_text(plan: PlanDocument, timeline: TimelineDocument) -> str:
    lines = [f"title: {clean(plan.title)}"]
    if plan.idea:
        lines.append(f"idea: {clean(plan.idea)}")
    if plan.tempo_bpm is not None:
        lines.append(f"planned tempo: {plan.tempo_bpm} bpm")
    if plan.instrumental:
        lines.append("instrumental: yes")
    if plan.global_style.tags:
        lines.append("style: " + ", ".join(map(clean, plan.global_style.tags)))
    if plan.global_style.avoid:
        lines.append("avoid: " + ", ".join(map(clean, plan.global_style.avoid)))
    spans = {span.section_id: span for span in timeline.sections}
    for index, section in enumerate(plan.sections, 1):
        span = spans[section.id]
        label = clean(section.label) if section.label else section.kind.value
        details = [f"s{index}: {label} ({span.start_ms / 1000:.3f}s-{span.end_ms / 1000:.3f}s)"]
        if section.instrumental:
            details.append("instrumental")
        details.extend(map(clean, (*section.style.tags, *section.delivery)))
        if section.style.avoid:
            details.append("avoid " + ", ".join(map(clean, section.style.avoid)))
        if section.notes:
            details.append(clean(section.notes))
        lines.append(" | ".join(details))
    return "\n".join(lines)


def _lyrics_snapshot(
    lyrics: LyricsDocument | None, timeline: TimelineDocument, line_keys: Mapping[int, str]
) -> tuple[TimedLyricSnapshot, ...]:
    if lyrics is None:
        return ()
    lines = {section.section_id: section.lines for section in lyrics.sections}
    return tuple(
        TimedLyricSnapshot(
            text=lines[span.section_id][span.line_index].text,
            cut=line_keys[span.start_ms],
            start_ms=span.start_ms,
            end_ms=span.end_ms,
        )
        for span in timeline.lines
    )


def _cast_warnings(saved: CreatedStoryboard) -> Iterator[RunWarning]:
    """What the save left out. The executor adds the members to those already gone at claim."""
    if saved.cast_removed:
        yield RunWarning(CAST_MEMBER_UNAVAILABLE, count=saved.cast_removed)
    if saved.looks_cleared:
        yield RunWarning(CAST_LOOK_UNAVAILABLE, count=saved.looks_cleared)


class StoryboardHandler:
    kind = StudioRunKind.STORYBOARD
    prompt_version = PROMPT_VERSION

    def __init__(self) -> None:
        self._graph = compile_director_graph()

    def decode_request(self, stored: Mapping[str, object]) -> RunRequest:
        return decode_request_as(stored, StoryboardRunRequest)

    async def load(
        self,
        session: AsyncSession,
        run: StudioRun,
        request: RunRequest,
        context: RunContextSnapshot,
    ) -> LoadedRun:
        inputs = require_inputs(run)
        if not isinstance(inputs, StoryboardRunInputs) or not isinstance(
            request, StoryboardRunRequest
        ):
            raise PlannerStateError("the director was given another kind's run")
        owner: _Owner = {"user_id": run.user_id, "product_id": run.product_id}
        audio = await StudioTrackAudioRepository(session).get_on_track(
            inputs.audio_version_id, run.track_id, **owner
        )
        if audio is None:
            raise PlannerStateError("the director audio input is missing")
        timeline_row = await require_complete_timeline(
            session, inputs.timeline_id, audio.id, **owner
        )
        timeline = decode_stored_timeline(timeline_row.schema_version, timeline_row.content)
        plan_row = await load_input_version(
            session, run, inputs.plan_version_id, StudioDocumentKind.PLAN
        )
        lyrics_row = None
        if inputs.lyrics_version_id is not None:
            lyrics_row = await load_input_version(
                session, run, inputs.lyrics_version_id, StudioDocumentKind.LYRICS
            )
        plan = decode_plan(plan_row)
        lyrics = decode_lyrics(lyrics_row) if lyrics_row is not None else None

        _, analysis_row = await read_audio_analysis(session, audio.id, **owner)
        analysis = analysis_content(analysis_row) if analysis_row is not None else None
        summary = None
        if analysis_row is not None and analysis is not None:
            summary = AnalysisSummary(
                source=AudioAnalysisSource(analysis_row.source),
                bpm=analysis.bpm,
                time_signature=analysis.time_signature,
                key=analysis.key,
                section_labels=tuple(section.label for section in analysis.sections),
                downbeat_count=sum(beat.bar == 1 for beat in analysis.beats),
            )
        menu = prepare_cut_menu(timeline, plan, lyrics, analysis, audio.duration_ms)
        cast = await _cast_snapshot(session, inputs.cast_member_ids, owner)
        warnings: list[RunWarning] = []
        if missing := len(inputs.cast_member_ids) - len(cast):
            warnings.append(RunWarning(CAST_MEMBER_UNAVAILABLE, count=missing))
        if menu.thinned:
            warnings.append(RunWarning(CUT_MENU_THINNED, count=menu.thinned))
        snapshot = replace(
            context,
            input_plan_version_id=plan_row.id,
            input_plan_content_hash=plan_row.content_hash,
            input_lyrics_version_id=lyrics_row.id if lyrics_row is not None else None,
            input_lyrics_content_hash=lyrics_row.content_hash if lyrics_row is not None else None,
            cast=cast,
            analysis=summary,
            cuts=menu.points,
            director=DirectorSnapshot(
                brief=request.brief,
                aspect_ratio=inputs.aspect_ratio,
                parent_id=audio.current_storyboard_id,
                plan_text=_plan_text(plan, timeline),
                lyrics=_lyrics_snapshot(lyrics, timeline, menu.line_keys),
            ),
        )
        return LoadedRun(snapshot, inputs, WorkingDocuments(plan=plan), tuple(warnings))

    async def run(
        self, claimed: ClaimedRun, *, llm: StructuredLlmPort, on_stage: StageCallback
    ) -> RunOutcome:
        if claimed.documents.plan is None:
            raise PlannerStateError("the director plan input is missing")
        return await run_director_graph(
            self._graph, claimed.context, claimed.documents.plan, DirectorDeps(llm, on_stage)
        )

    async def save(
        self, session: AsyncSession, claimed: ClaimedRun, outcome: RunOutcome
    ) -> SavedRun:
        director = claimed.context.director
        inputs = claimed.inputs
        if (
            not isinstance(outcome, StoryboardReady)
            or not isinstance(inputs, StoryboardRunInputs)
            or director is None
        ):
            raise PlannerStateError("the director was asked to save another kind's outcome")
        service = StoryboardService(session)

        async def save_under(parent: UUID | None) -> CreatedStoryboard:
            return await service.create(
                inputs.audio_version_id,
                claimed.user_id,
                claimed.product_id,
                StoryboardCreate(
                    content=outcome.storyboard,
                    timeline_id=inputs.timeline_id,
                    parent_id=parent,
                    make_current=False,
                ),
                origin=StudioStoryboardOrigin.DIRECTOR,
                drop_missing_cast=True,
            )

        lineage: tuple[RunWarning, ...] = ()
        try:
            saved = await save_under(director.parent_id)
        except StoryboardNotFound:
            # The claim holds no document lock. Match the existing run lineage fallback if the
            # old current version was switched out and deleted before this result could save.
            audio = await StudioTrackAudioRepository(session).get_on_track(
                inputs.audio_version_id,
                claimed.track_id,
                user_id=claimed.user_id,
                product_id=claimed.product_id,
            )
            if audio is None:
                raise PlannerStateError("the director audio input vanished") from None
            saved = await save_under(audio.current_storyboard_id)
            lineage = (RunWarning(WARNING_PARENT_VERSION_REPLACED),)
        return SavedRun(
            result_storyboard_id=saved.out.id, warnings=(*lineage, *_cast_warnings(saved))
        )
