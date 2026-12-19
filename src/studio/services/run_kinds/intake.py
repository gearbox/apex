"""The request side of a run kind: normalize the body, and resolve what the run works on.

``StudioRunService.submit`` calls these under the **track lock**. Resolution reads and writes
nothing and costs nothing: a wrong or missing input is a ``4xx`` here, before any run row or
ledger entry exists (P2a-40). What it returns is stored on the run as ``inputs`` and is all the
worker ever uses - the track's current pointers are never consulted again, so an idempotent replay
can never conflict because they moved.

No ``langgraph`` here: the API process imports this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, TypedDict
from uuid import UUID  # noqa: TC003 - runtime: dataclass annotations

from src.core.enums import StudioDocumentKind, StudioMemoryStatus, StudioRunKind
from src.db.repositories.studio import (
    StudioArtistMemoryRepository,
    StudioArtistRepository,
    StudioDocumentVersionRepository,
    StudioProjectRepository,
    StudioTrackRepository,
)
from src.db.repositories.studio_cast import StudioCastMemberRepository
from src.db.repositories.studio_storyboard import StudioStoryboardRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.constraints import MEMORY_CONTEXT_BUDGET, STORYBOARD_SHOT_MIN_MS
from src.studio.errors import (
    AudioHasNoTimeline,
    AudioTooShortForStoryboard,
    AudioVersionNotFound,
    CastMemberNotFound,
    DocumentIssue,
    LyricsRequired,
    LyricsVersionNotFound,
    PlanRequired,
    PlanVersionNotFound,
    ShotNotFound,
    StoryboardNotFound,
    StudioDocumentInvalid,
    StudioNotFound,
    TrackHasNoAudio,
)
from src.studio.planner.memories import rendered_size
from src.studio.run_requests import (
    LyricsRunRequest,
    PlanRunRequest,
    PromoRunInputs,
    PromoRunRequest,
    ResolvedRunInputs,
    ReviseLyricsRunRequest,
    RunInputs,
    RunRequest,
    ShotPromptRunInputs,
    ShotPromptRunRequest,
    StoryboardRunInputs,
    StoryboardRunRequest,
    normalize_run_request,
)
from src.studio.services.mappers import decode_lyrics, decode_plan, memory_snapshot
from src.studio.services.storyboard import require_complete_timeline
from src.studio.storyboard import decode_stored_storyboard
from src.studio.takes import find_shot
from src.studio.validation import is_instrumental, normalize_lyrics

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.db.models.studio import StudioDocumentVersion, StudioTrack
    from src.studio.documents import LyricsDocument, PlanDocument
    from src.studio.planner.context import MemorySnapshot

__all__ = ["IntakeContext", "RunIntake", "check_memory_pins", "intake_for"]


@dataclass(frozen=True, slots=True)
class IntakeContext:
    """Whose track the run is for, and the request transaction to read through."""

    session: AsyncSession
    track_id: UUID
    user_id: UUID
    product_id: str


class RunIntake(Protocol):
    """The request side of one run kind."""

    @property
    def kind(self) -> StudioRunKind:
        """The kind this intake serves."""
        ...

    def normalize(self, request: RunRequest) -> RunRequest:
        """The request as it is stored and hashed.

        Raises:
            StudioDocumentInvalid: With every issue found.
        """
        ...

    async def resolve_inputs(
        self, context: IntakeContext, request: RunRequest
    ) -> ResolvedRunInputs | None:
        """What the run works on (``None`` when it needs nothing resolved).

        Raises:
            StudioNotFound: The track is not the caller's.
            StudioError: An input is wrong or missing (``plan_version_not_found``, ``plan_required``,
                ``lyrics_version_not_found``, ``lyrics_required``, ``document_invalid`` ...).
        """
        ...


async def _read_track(
    context: IntakeContext,
) -> tuple[StudioTrack, StudioDocumentVersion | None, StudioDocumentVersion | None]:
    """The track and the rows its current pointers name, in one consistent read."""
    found = await StudioTrackRepository(context.session).get_with_current_versions(
        context.track_id, user_id=context.user_id, product_id=context.product_id
    )
    if found is None:
        raise StudioNotFound
    return found[0], found[1], found[2]


async def _version_of(
    context: IntakeContext, version_id: UUID, kind: StudioDocumentKind
) -> StudioDocumentVersion | None:
    """A version of this track and kind, or ``None``."""
    row = await StudioDocumentVersionRepository(context.session).get_on_track(
        version_id, context.track_id, user_id=context.user_id, product_id=context.product_id
    )
    return row if row is not None and row.kind == kind.value else None


async def _artist_default_language(context: IntakeContext, track: StudioTrack) -> str | None:
    """The default language of the project's artist, if it has one."""
    profile = await StudioProjectRepository(context.session).get(
        track.library_project_id, user_id=context.user_id, product_id=context.product_id
    )
    if profile is None or profile.artist_id is None:
        return None
    artist = await StudioArtistRepository(context.session).get(
        profile.artist_id, user_id=context.user_id, product_id=context.product_id
    )
    return artist.default_language if artist is not None else None


class PlanIntake:
    """``plan``: nothing to resolve."""

    kind = StudioRunKind.PLAN

    def normalize(self, request: RunRequest) -> RunRequest:
        return normalize_run_request(request)

    async def resolve_inputs(self, context: IntakeContext, request: RunRequest) -> RunInputs | None:  # noqa: ARG002
        return None


class LyricsIntake:
    """``lyrics``: the plan to write for, and the language."""

    kind = StudioRunKind.LYRICS

    def normalize(self, request: RunRequest) -> RunRequest:
        return normalize_run_request(request)

    async def resolve_inputs(self, context: IntakeContext, request: RunRequest) -> RunInputs | None:
        if not isinstance(request, LyricsRunRequest):
            raise TypeError("lyrics intake given another kind's request")
        track, plan_row, lyrics_row = await _read_track(context)
        if request.plan_version_id is not None:
            plan_row = await _version_of(context, request.plan_version_id, StudioDocumentKind.PLAN)
            if plan_row is None:
                raise PlanVersionNotFound
        elif plan_row is None:
            raise PlanRequired
        plan = decode_plan(plan_row)

        issues: list[DocumentIssue] = []
        if plan.instrumental or all(is_instrumental(section) for section in plan.sections):
            issues.append(DocumentIssue("plan_version_id", "plan_has_no_vocal_sections"))
        language = request.language
        if language is None and lyrics_row is not None:
            language = decode_lyrics(lyrics_row).language
        if language is None:
            language = await _artist_default_language(context, track)
        if language is None:
            issues.append(DocumentIssue("language", "language_required"))
        if issues or language is None:
            raise StudioDocumentInvalid(tuple(issues))
        return RunInputs(plan_version_id=plan_row.id, language=language)


def _prefixed(issues: tuple[DocumentIssue, ...], prefix: str) -> tuple[DocumentIssue, ...]:
    return tuple(
        DocumentIssue(f"{prefix}.{issue.path}" if issue.path else prefix, issue.code)
        for issue in issues
    )


def _target_issues(
    request: ReviseLyricsRunRequest, plan: PlanDocument, lyrics: LyricsDocument
) -> list[DocumentIssue]:
    """Every target that cannot be revised, addressed in the request (``targets.sections[i]``)."""
    sections = {section.id: section for section in plan.sections}
    sizes = {section.section_id: len(section.lines) for section in lyrics.sections}
    issues: list[DocumentIssue] = []
    for index, section_id in enumerate(request.targets.sections):
        path = f"targets.sections[{index}]"
        section = sections.get(section_id)
        if section is None:
            issues.append(DocumentIssue(path, "unknown_section"))
        elif plan.instrumental or is_instrumental(section):
            issues.append(DocumentIssue(path, "instrumental_section"))
    issues.extend(
        DocumentIssue(f"targets.lines[{index}]", "line_out_of_range")
        for index, target in enumerate(request.targets.lines)
        if target.line >= sizes.get(target.section_id, 0)
    )
    return issues


class ReviseLyricsIntake:
    """``revise_lyrics``: the lyrics to revise, their plan, and whether the targets fit them."""

    kind = StudioRunKind.REVISE_LYRICS

    def normalize(self, request: RunRequest) -> RunRequest:
        return normalize_run_request(request)

    async def resolve_inputs(self, context: IntakeContext, request: RunRequest) -> RunInputs | None:
        if not isinstance(request, ReviseLyricsRunRequest):
            raise TypeError("revise intake given another kind's request")
        _, _, lyrics_row = await _read_track(context)
        if request.lyrics_version_id is not None:
            lyrics_row = await _version_of(
                context, request.lyrics_version_id, StudioDocumentKind.LYRICS
            )
            if lyrics_row is None:
                raise LyricsVersionNotFound
        elif lyrics_row is None:
            raise LyricsRequired
        if lyrics_row.based_on_plan_version_id is None:  # pragma: no cover - a database CHECK
            raise RuntimeError("lyrics version without a plan")
        plan_row = await _version_of(
            context, lyrics_row.based_on_plan_version_id, StudioDocumentKind.PLAN
        )
        if plan_row is None:  # pragma: no cover - a composite foreign key
            raise RuntimeError("lyrics version whose plan is missing")
        plan = decode_plan(plan_row)
        lyrics = decode_lyrics(lyrics_row)

        # A revision starts from lyrics that are valid today (P2a-47): finding out after the
        # model was paid would be too late.
        try:
            normalize_lyrics(lyrics, plan)
        except StudioDocumentInvalid as exc:
            raise StudioDocumentInvalid(_prefixed(exc.issues, "lyrics")) from None
        if issues := _target_issues(request, plan, lyrics):
            raise StudioDocumentInvalid(tuple(issues))
        return RunInputs(
            plan_version_id=plan_row.id,
            lyrics_version_id=lyrics_row.id,
            language=lyrics.language,
        )


class _Owner(TypedDict):
    user_id: UUID
    product_id: str


class StoryboardIntake:
    kind = StudioRunKind.STORYBOARD

    def normalize(self, request: RunRequest) -> RunRequest:
        return normalize_run_request(request)

    async def resolve_inputs(
        self, context: IntakeContext, request: RunRequest
    ) -> StoryboardRunInputs:
        if not isinstance(request, StoryboardRunRequest):
            raise TypeError("storyboard intake given another kind's request")
        audio_repo = StudioTrackAudioRepository(context.session)
        owner: _Owner = {"user_id": context.user_id, "product_id": context.product_id}
        if request.audio_version_id is None:
            audio = await audio_repo.get_current(context.track_id, **owner)
            if audio is None:
                raise TrackHasNoAudio
        else:
            audio = await audio_repo.get_on_track(
                request.audio_version_id, context.track_id, **owner
            )
            if audio is None:
                raise AudioVersionNotFound
        if audio.duration_ms < STORYBOARD_SHOT_MIN_MS:
            raise AudioTooShortForStoryboard(STORYBOARD_SHOT_MIN_MS)
        timeline_id = request.timeline_id or audio.current_timeline_id
        if timeline_id is None:
            raise AudioHasNoTimeline
        await require_complete_timeline(
            context.session, timeline_id, audio.id, context.user_id, context.product_id
        )

        plan_id = audio.plan_version_id
        if plan_id is None or await _version_of(context, plan_id, StudioDocumentKind.PLAN) is None:
            raise PlanVersionNotFound
        if (
            audio.lyrics_version_id is not None
            and await _version_of(context, audio.lyrics_version_id, StudioDocumentKind.LYRICS)
            is None
        ):
            raise LyricsVersionNotFound

        return StoryboardRunInputs(
            audio_version_id=audio.id,
            timeline_id=timeline_id,
            plan_version_id=plan_id,
            lyrics_version_id=audio.lyrics_version_id,
            cast_member_ids=await self._cast_ids(context, request.cast_member_ids),
            aspect_ratio=request.aspect_ratio,
        )

    async def _cast_ids(
        self, context: IntakeContext, requested: tuple[UUID, ...] | None
    ) -> tuple[UUID, ...]:
        owner: _Owner = {"user_id": context.user_id, "product_id": context.product_id}
        if requested is None:
            track, _, _ = await _read_track(context)
            profile = await StudioProjectRepository(context.session).get(
                track.library_project_id, **owner
            )
            if profile is None or profile.artist_id is None:
                return ()
            artist = await StudioArtistRepository(context.session).get(profile.artist_id, **owner)
            return (
                (artist.performer_cast_member_id,)
                if artist and artist.performer_cast_member_id
                else ()
            )
        members = await StudioCastMemberRepository(context.session).get_many(
            set(requested), **owner
        )
        known = {member.id for member in members}
        issues: list[DocumentIssue] = []
        seen: set[UUID] = set()
        for index, member_id in enumerate(requested):
            path = f"cast_member_ids[{index}]"
            if member_id not in known:
                issues.append(DocumentIssue(path, CastMemberNotFound.code))
            elif member_id in seen:
                issues.append(DocumentIssue(path, "duplicate_cast"))
            seen.add(member_id)
        if issues:
            raise StudioDocumentInvalid(tuple(issues))
        return requested


class ShotPromptIntake:
    """``shot_prompt``: the storyboard (of this track) and the shot it names."""

    kind = StudioRunKind.SHOT_PROMPT

    def normalize(self, request: RunRequest) -> RunRequest:
        return normalize_run_request(request)

    async def resolve_inputs(
        self, context: IntakeContext, request: RunRequest
    ) -> ShotPromptRunInputs:
        if not isinstance(request, ShotPromptRunRequest):
            raise TypeError("shot prompt intake given another kind's request")
        found = await StudioStoryboardRepository(context.session).get(
            request.storyboard_id, user_id=context.user_id, product_id=context.product_id
        )
        # Another track's storyboard is not this run's to read: the same 404 as an unknown one.
        if found is None or found[0].track_id != context.track_id:
            raise StoryboardNotFound
        row = found[0]
        document = decode_stored_storyboard(row.schema_version, row.content)
        if find_shot(document, request.shot_id) is None:
            raise ShotNotFound
        return ShotPromptRunInputs(
            storyboard_id=row.id, shot_id=request.shot_id, audio_version_id=row.audio_version_id
        )


class PromoIntake:
    """``promo``: the track's current plan and lyrics, plus its writing language."""

    kind = StudioRunKind.PROMO

    def normalize(self, request: RunRequest) -> RunRequest:
        return normalize_run_request(request)

    async def resolve_inputs(self, context: IntakeContext, request: RunRequest) -> PromoRunInputs:
        if not isinstance(request, PromoRunRequest):
            raise TypeError("promo intake given another kind's request")
        track, plan_row, lyrics_row = await _read_track(context)
        language = request.language
        if language is None and lyrics_row is not None:
            language = decode_lyrics(lyrics_row).language
        if language is None:
            language = await _artist_default_language(context, track)
        if language is None:
            raise StudioDocumentInvalid((DocumentIssue("language", "language_required"),))
        return PromoRunInputs(
            plan_version_id=plan_row.id if plan_row is not None else None,
            lyrics_version_id=lyrics_row.id if lyrics_row is not None else None,
            language=language,
        )


_INTAKES: dict[type, RunIntake] = {
    PlanRunRequest: PlanIntake(),
    LyricsRunRequest: LyricsIntake(),
    ReviseLyricsRunRequest: ReviseLyricsIntake(),
    StoryboardRunRequest: StoryboardIntake(),
    ShotPromptRunRequest: ShotPromptIntake(),
    PromoRunRequest: PromoIntake(),
}


def intake_for(request: RunRequest) -> RunIntake:
    """The intake of ``request``'s kind."""
    return _INTAKES[type(request)]


async def check_memory_pins(
    context: IntakeContext, library_project_id: UUID, memory_ids: Sequence[UUID]
) -> None:
    """Refuse a run whose pinned memories cannot ground it (P2b-1). Every kind; reads only.

    Each pin must be an **active** memory of the track's project artist, named once, and the pins
    together must fit the memory budget as the prompt will render them - nothing is truncated. An
    unknown id and another artist's (or user's, or product's) memory give the **same**
    ``memory_not_found``, so ownership is not probed. Every problem is reported at once.

    Args:
        context: Whose track the run is for, and the request transaction.
        library_project_id: The track's project: its artist owns the memories.
        memory_ids: The request's ``memory_ids``, in request order.

    Raises:
        StudioDocumentInvalid: ``memory_ids`` / ``no_artist`` (the project has no artist), or
            ``memory_ids[i]`` / ``memory_not_found`` | ``memory_archived`` | ``duplicate_memory``,
            or ``memory_ids`` / ``memories_over_budget``.
    """
    if not memory_ids:
        return
    profile = await StudioProjectRepository(context.session).get(
        library_project_id, user_id=context.user_id, product_id=context.product_id
    )
    if profile is None or profile.artist_id is None:
        raise StudioDocumentInvalid((DocumentIssue("memory_ids", "no_artist"),))
    owned = {
        memory.id: memory
        for memory in await StudioArtistMemoryRepository(context.session).get_many_owned(
            memory_ids,
            artist_id=profile.artist_id,
            user_id=context.user_id,
            product_id=context.product_id,
        )
    }
    issues: list[DocumentIssue] = []
    seen: set[UUID] = set()
    pinned: list[MemorySnapshot] = []
    for index, memory_id in enumerate(memory_ids):
        path = f"memory_ids[{index}]"
        memory = owned.get(memory_id)
        if memory is None:
            issues.append(DocumentIssue(path, "memory_not_found"))
        elif memory_id in seen:
            issues.append(DocumentIssue(path, "duplicate_memory"))
        elif memory.status != StudioMemoryStatus.ACTIVE.value:
            issues.append(DocumentIssue(path, "memory_archived"))
        else:
            pinned.append(memory_snapshot(memory))
        seen.add(memory_id)
    if rendered_size(pinned) > MEMORY_CONTEXT_BUDGET:
        issues.append(DocumentIssue("memory_ids", "memories_over_budget"))
    if issues:
        raise StudioDocumentInvalid(tuple(issues))
