"""Versioned shot lists. Mutations lock the track, then audio, before touching a storyboard."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import msgspec
from sqlalchemy.exc import IntegrityError

from src.api.schemas.pagination import (
    CursorPage,
    decode_version_number_cursor,
    encode_version_number_cursor,
)
from src.api.schemas.studio_storyboards import StoryboardOut, StoryboardSummaryOut
from src.core.enums import StudioDocumentKind, StudioStoryboardOrigin
from src.db.integrity import violated_constraint
from src.db.models.studio import STORYBOARD_PARENT_FK, TRACK_AUDIO_CURRENT_STORYBOARD_FK
from src.db.repositories.studio import StudioDocumentVersionRepository, StudioRunRepository
from src.db.repositories.studio_cast import StudioCastLookRepository, StudioCastMemberRepository
from src.db.repositories.studio_storyboard import StudioStoryboardRepository
from src.db.repositories.studio_timeline import StudioAudioTimelineRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.constraints import MAX_STORYBOARDS_PER_AUDIO
from src.studio.errors import (
    AudioVersionNotFound,
    InvalidCursor,
    StoryboardHasChildren,
    StoryboardInUseByRun,
    StoryboardIsCurrent,
    StoryboardLimitReached,
    StoryboardNotFound,
    StudioDocumentInvalid,
    TimelineIncomplete,
    TimelineNotFound,
)
from src.studio.services.mappers import decode_plan
from src.studio.services.track_audio import build_audio_outs, lock_owned_audio
from src.studio.storyboard import (
    STORYBOARD_SCHEMA_VERSION,
    decode_stored_storyboard,
    is_complete,
    normalize_storyboard,
    storyboard_hash,
    validate_storyboard,
    without_missing_cast,
)

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.studio import TrackAudioOut
    from src.api.schemas.studio_storyboards import StoryboardCreate
    from src.db.models.studio import StudioStoryboard
    from src.db.repositories.studio_storyboard import StoryboardSummary
    from src.db.repositories.studio_timeline import TimelineRow
    from src.studio.storyboard import CastLookup, StoryboardDocument


def _out(row: StudioStoryboard, duration_ms: int) -> StoryboardOut:
    content = decode_stored_storyboard(row.schema_version, row.content)
    return StoryboardOut(
        id=row.id,
        audio_version_id=row.audio_version_id,
        timeline_id=row.timeline_id,
        version_number=row.version_number,
        parent_id=row.parent_id,
        origin=StudioStoryboardOrigin(row.origin),
        is_complete=row.is_complete,
        shot_count=sum(len(scene.shots) for scene in content.scenes),
        duration_ms=duration_ms,
        created_at=row.created_at,
        content=content,
    )


def _summary(row: StoryboardSummary) -> StoryboardSummaryOut:
    return StoryboardSummaryOut(
        id=row.id,
        audio_version_id=row.audio_version_id,
        timeline_id=row.timeline_id,
        version_number=row.version_number,
        parent_id=row.parent_id,
        origin=StudioStoryboardOrigin(row.origin),
        is_complete=row.is_complete,
        shot_count=row.shot_count,
        duration_ms=row.duration_ms,
        created_at=row.created_at,
    )


async def require_complete_timeline(
    session: AsyncSession, timeline_id: UUID, audio_id: UUID, user_id: UUID, product_id: str
) -> TimelineRow:
    row = await StudioAudioTimelineRepository(session).get(
        timeline_id, user_id=user_id, product_id=product_id
    )
    if row is None or row.audio_version_id != audio_id:
        raise TimelineNotFound
    if not row.is_complete:
        raise TimelineIncomplete
    return row


@dataclass(frozen=True, slots=True)
class CreatedStoryboard:
    """The version :meth:`StoryboardService.create` saved, or found."""

    out: StoryboardOut
    created: bool
    """``False``: an identical sibling already existed, and this is it."""
    cast_removed: int = 0
    """Distinct cast members left out because they no longer exist (``drop_missing_cast``)."""
    looks_cleared: int = 0
    """Distinct looks left out because they are no longer their member's (``drop_missing_cast``)."""


class StoryboardService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._audio = StudioTrackAudioRepository(session)
        self._storyboards = StudioStoryboardRepository(session)

    async def _get(
        self, storyboard_id: UUID, user_id: UUID, product_id: str, *, audio_id: UUID | None = None
    ) -> tuple[StudioStoryboard, int]:
        found = await self._storyboards.get(storyboard_id, user_id=user_id, product_id=product_id)
        if found is None or (audio_id is not None and found[0].audio_version_id != audio_id):
            raise StoryboardNotFound
        return found

    async def get(self, storyboard_id: UUID, user_id: UUID, product_id: str) -> StoryboardOut:
        return _out(*await self._get(storyboard_id, user_id, product_id))

    async def list_page(
        self, audio_id: UUID, user_id: UUID, product_id: str, *, limit: int, cursor: str | None
    ) -> CursorPage[StoryboardSummaryOut]:
        try:
            before = decode_version_number_cursor(cursor) if cursor is not None else None
        except ValueError as exc:
            raise InvalidCursor from exc
        if await self._audio.get(audio_id, user_id=user_id, product_id=product_id) is None:
            raise AudioVersionNotFound
        rows = await self._storyboards.list_page(
            audio_id, user_id=user_id, product_id=product_id, limit=limit, before=before
        )
        page, has_more = rows[:limit], len(rows) > limit
        return CursorPage(
            items=[_summary(row) for row in page],
            limit=limit,
            has_more=has_more,
            next_cursor=encode_version_number_cursor(page[-1].version_number) if has_more else None,
        )

    async def create(
        self,
        audio_id: UUID,
        user_id: UUID,
        product_id: str,
        data: StoryboardCreate,
        *,
        origin: StudioStoryboardOrigin,
        drop_missing_cast: bool = False,
    ) -> CreatedStoryboard:
        """Save ``data`` as a version of the audio's storyboard, or find the identical sibling.

        Args:
            audio_id: The audio version the storyboard belongs to.
            user_id: Its owner.
            product_id: The owner's product.
            data: The document, the timeline it was cut to, its parent and whether to select it.
            origin: Who wrote it. Chosen by the server.
            drop_missing_cast: What a reference to cast that does not exist means. ``False`` (a
                user's own document) refuses it. ``True`` is for the director alone: cast stays
                editable while a run works, so a member or look deleted meanwhile is taken out of
                the document (:func:`~src.studio.storyboard.without_missing_cast`) and a paid
                result is kept. The removal and the validation see the same read of the cast.

        Raises:
            StudioDocumentInvalid: With every issue found in the document.
            AudioVersionNotFound: The audio version is not the caller's.
            TimelineNotFound: The timeline is not one of this audio's.
            TimelineIncomplete: The timeline is not complete.
            StoryboardNotFound: The parent is not one of this audio's storyboards.
            StoryboardLimitReached: The audio already holds the most versions it may.
        """
        document = normalize_storyboard(data.content)
        audio = await lock_owned_audio(self._session, audio_id, user_id, product_id)
        await require_complete_timeline(
            self._session, data.timeline_id, audio_id, user_id, product_id
        )
        if data.parent_id is not None:
            await self._get(data.parent_id, user_id, product_id, audio_id=audio_id)

        cast_lookup: CastLookup | None = None
        cast_removed = looks_cleared = 0
        if drop_missing_cast:
            # Before the hash: the sibling and the new row are the document that is kept.
            cast_lookup = await self._cast_lookup(document, user_id, product_id)
            document, cast_removed, looks_cleared = without_missing_cast(document, cast_lookup)
        digest = storyboard_hash(document, data.timeline_id)
        sibling = await self._storyboards.find_sibling(audio_id, data.parent_id, digest)
        if sibling is not None:
            await self._select_if_requested(audio_id, sibling, data, audio.current_storyboard_id)
            return CreatedStoryboard(
                await self.get(sibling, user_id, product_id), False, cast_removed, looks_cleared
            )

        if audio.plan_version_id is None:
            raise RuntimeError("a storyboard timeline has no linked plan")
        plan_row = await StudioDocumentVersionRepository(self._session).get_on_track(
            audio.plan_version_id, audio.track_id, user_id=user_id, product_id=product_id
        )
        if plan_row is None or plan_row.kind != StudioDocumentKind.PLAN.value:
            raise RuntimeError("a storyboard timeline's linked plan is missing")
        if cast_lookup is None:
            cast_lookup = await self._cast_lookup(document, user_id, product_id)
        issues = validate_storyboard(
            document,
            duration_ms=audio.duration_ms,
            plan=decode_plan(plan_row),
            cast_lookup=cast_lookup,
        )
        if issues:
            raise StudioDocumentInvalid(tuple(issues))
        if await self._storyboards.count_for_audio(audio_id) >= MAX_STORYBOARDS_PER_AUDIO:
            raise StoryboardLimitReached(MAX_STORYBOARDS_PER_AUDIO)

        content: dict[str, object] = msgspec.json.decode(msgspec.json.encode(document), type=dict)
        try:
            decode_stored_storyboard(STORYBOARD_SCHEMA_VERSION, content)
        except msgspec.ValidationError as exc:
            raise RuntimeError("studio storyboard would not decode after normalization") from exc
        async with self._session.begin_nested():
            row = await self._storyboards.insert(
                audio=audio,
                timeline_id=data.timeline_id,
                parent_id=data.parent_id,
                origin=origin.value,
                version_number=await self._storyboards.allocate_number(audio_id),
                schema_version=STORYBOARD_SCHEMA_VERSION,
                content=content,
                content_hash=digest,
                is_complete=is_complete(document, duration_ms=audio.duration_ms),
            )
        await self._select_if_requested(audio_id, row.id, data, audio.current_storyboard_id)
        return CreatedStoryboard(_out(row, audio.duration_ms), True, cast_removed, looks_cleared)

    async def _cast_lookup(
        self, document: StoryboardDocument, user_id: UUID, product_id: str
    ) -> dict[UUID, set[UUID]]:
        member_ids = {
            item.cast_member_id
            for scene in document.scenes
            for shot in scene.shots
            for item in shot.cast
        }
        members = await StudioCastMemberRepository(self._session).get_many(
            member_ids, user_id=user_id, product_id=product_id
        )
        lookup: dict[UUID, set[UUID]] = {member.id: set() for member in members}
        for look in await StudioCastLookRepository(self._session).list_for_members(
            lookup.keys(), user_id=user_id, product_id=product_id
        ):
            lookup[look.cast_member_id].add(look.id)
        return lookup

    async def _select_if_requested(
        self, audio_id: UUID, storyboard_id: UUID, data: StoryboardCreate, current: UUID | None
    ) -> None:
        if data.make_current and storyboard_id != current:
            await self._storyboards.set_current(audio_id, storyboard_id)

    async def set_current(
        self, audio_id: UUID, user_id: UUID, product_id: str, storyboard_id: UUID | None
    ) -> TrackAudioOut:
        audio = await lock_owned_audio(self._session, audio_id, user_id, product_id)
        if storyboard_id is not None:
            await self._get(storyboard_id, user_id, product_id, audio_id=audio_id)
        if audio.current_storyboard_id != storyboard_id:
            await self._storyboards.set_current(audio_id, storyboard_id)
        row = await self._audio.get(audio_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise AudioVersionNotFound
        return (await build_audio_outs(self._session, [row], user_id))[0]

    async def delete(self, storyboard_id: UUID, user_id: UUID, product_id: str) -> None:
        found, _ = await self._get(storyboard_id, user_id, product_id)
        try:
            audio = await lock_owned_audio(
                self._session, found.audio_version_id, user_id, product_id
            )
        except AudioVersionNotFound as exc:
            raise StoryboardNotFound from exc
        await self._get(storyboard_id, user_id, product_id)
        # P2a-41: a run that reads this storyboard may not lose it. A shot-prompt run is submitted
        # under the track lock this request holds too, so none can start between check and delete.
        if await StudioRunRepository(self._session).active_run_uses_storyboard(
            audio.track_id, storyboard_id
        ):
            raise StoryboardInUseByRun
        if audio.current_storyboard_id == storyboard_id:
            raise StoryboardIsCurrent
        if await self._storyboards.has_children(audio.id, storyboard_id):
            raise StoryboardHasChildren
        try:
            async with self._session.begin_nested():
                await self._storyboards.delete(
                    storyboard_id, user_id=user_id, product_id=product_id
                )
        except IntegrityError as exc:
            match violated_constraint(
                exc, frozenset({TRACK_AUDIO_CURRENT_STORYBOARD_FK, STORYBOARD_PARENT_FK})
            ):
                case "fk_studio_track_audio_current_storyboard":
                    raise StoryboardIsCurrent from exc
                case "fk_studio_storyboards_parent":
                    raise StoryboardHasChildren from exc
                case _:
                    raise
