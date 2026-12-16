"""Tracks of a studio project (``/v1/studio/projects/{id}/tracks``, ``/v1/studio/tracks/{id}``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import msgspec
import structlog

from src.api.schemas.studio import TrackCreate, TrackDetail, TrackOut, TrackPatch
from src.db.repositories.studio import (
    StudioProjectRepository,
    StudioRunRepository,
    StudioTrackRepository,
)
from src.db.repositories.studio_final_cuts import StudioFinalCutRepository
from src.db.repositories.studio_suno import StudioSunoRepository
from src.db.repositories.studio_takes import StudioShotPickRepository, StudioTakeRepository
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.studio.constraints import collect_text_issues
from src.studio.errors import (
    DocumentIssue,
    FinalCutInProgress,
    RunInProgress,
    StudioDocumentInvalid,
    StudioNotFound,
    SunoGenerationInProgress,
    TakesInProgress,
    TrackLimitReached,
    TrackOrderMismatch,
)
from src.studio.services.mappers import (
    lyrics_version_detail,
    plan_version_detail,
    require_current_rows,
)
from src.studio.services.read_models import build_track_out, build_track_outs
from src.studio.services.track_audio import build_audio_outs
from src.studio.validation import normalize_block, normalize_text

if TYPE_CHECKING:
    from collections.abc import Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.services.library_holds import AssetHoldService

__all__ = ["MAX_TRACKS_PER_PROJECT", "TrackService"]

logger = structlog.get_logger(__name__)

MAX_TRACKS_PER_PROJECT: Final = 64


def _normalize_title(raw: str, issues: list[DocumentIssue]) -> str:
    """NFC / trim / collapse ``raw`` and append an issue if it becomes empty.

    Length (RD6) is checked by the caller's ``collect_text_issues`` over the request Struct,
    never twice.
    """
    title = normalize_text(raw)
    if not title:
        issues.append(DocumentIssue("title", "empty_after_normalization"))
    return title


class TrackService:
    """Create, order, rename and delete tracks; open one with its current documents and audio."""

    def __init__(self, session: AsyncSession, holds: AssetHoldService) -> None:
        self._session = session
        self._holds = holds
        self._profiles = StudioProjectRepository(session)
        self._tracks = StudioTrackRepository(session)
        self._runs = StudioRunRepository(session)
        self._generations = StudioSunoRepository(session)
        self._audio = StudioTrackAudioRepository(session)

    async def create(
        self, library_project_id: UUID, user_id: UUID, product_id: str, title: str
    ) -> TrackOut:
        issues: list[DocumentIssue] = []
        normalized = _normalize_title(title, issues)
        collect_text_issues(TrackCreate(title=normalized), issues)
        if issues:
            raise StudioDocumentInvalid(tuple(issues))
        # The profile lock serializes position allocation and the cap against concurrent creates,
        # reorders and project deletion.
        profile = await self._profiles.lock(
            library_project_id, user_id=user_id, product_id=product_id
        )
        if profile is None:
            raise StudioNotFound
        if (
            await self._tracks.count_for_project(
                library_project_id, user_id=user_id, product_id=product_id
            )
            >= MAX_TRACKS_PER_PROJECT
        ):
            raise TrackLimitReached
        track = await self._tracks.insert(
            user_id=user_id,
            product_id=product_id,
            library_project_id=library_project_id,
            position=await self._tracks.next_position(library_project_id),
            title=normalized,
        )
        logger.info(
            "studio.track_created",
            track_id=str(track.id),
            project_id=str(library_project_id),
            position=track.position,
        )
        return await build_track_out(self._session, track, user_id=user_id, product_id=product_id)

    async def list_for_project(
        self, library_project_id: UUID, user_id: UUID, product_id: str
    ) -> list[TrackOut]:
        profile = await self._profiles.get(
            library_project_id, user_id=user_id, product_id=product_id
        )
        if profile is None:
            raise StudioNotFound
        tracks = await self._tracks.list_for_project(
            library_project_id, user_id=user_id, product_id=product_id
        )
        return await build_track_outs(self._session, tracks, user_id=user_id, product_id=product_id)

    async def reorder(
        self,
        library_project_id: UUID,
        user_id: UUID,
        product_id: str,
        track_ids: Sequence[UUID],
    ) -> list[TrackOut]:
        """Apply a new order. ``track_ids`` must be exactly the project's track set."""
        profile = await self._profiles.lock(
            library_project_id, user_id=user_id, product_id=product_id
        )
        if profile is None:
            raise StudioNotFound
        existing = await self._tracks.list_for_project(
            library_project_id, user_id=user_id, product_id=product_id
        )
        if len(track_ids) != len(existing) or set(track_ids) != {t.id for t in existing}:
            raise TrackOrderMismatch
        await self._tracks.reorder(
            library_project_id, track_ids, user_id=user_id, product_id=product_id
        )
        logger.info(
            "studio.track_reordered", project_id=str(library_project_id), count=len(track_ids)
        )
        reordered = await self._tracks.list_for_project(
            library_project_id, user_id=user_id, product_id=product_id
        )
        return await build_track_outs(
            self._session, reordered, user_id=user_id, product_id=product_id
        )

    async def get_detail(self, track_id: UUID, user_id: UUID, product_id: str) -> TrackDetail:
        # The track and the rows its pointers name come from ONE statement, so a concurrent
        # "switch current + delete the old version" cannot leave a pointer without its row.
        found = await self._tracks.get_with_current_versions(
            track_id, user_id=user_id, product_id=product_id
        )
        if found is None:
            raise StudioNotFound
        track = found[0]
        # A non-null pointer whose row cannot be read is a broken invariant: raise (RD5), do not
        # return a track that silently claims to have no current document.
        plan_row, lyrics_row = require_current_rows(track, found[1], found[2])
        current_plan = plan_version_detail(plan_row, track) if plan_row is not None else None
        current_lyrics = (
            lyrics_version_detail(lyrics_row, track) if lyrics_row is not None else None
        )
        # The current audio is read through the track's pointer in ONE statement (its own
        # snapshot): the pointer reported below is the one whose row was read, never a dangling one.
        audio_row = await self._audio.get_current(track_id, user_id=user_id, product_id=product_id)
        current_audio = (
            (await build_audio_outs(self._session, [audio_row], user_id))[0]
            if audio_row is not None
            else None
        )
        base = await build_track_out(self._session, track, user_id=user_id, product_id=product_id)
        return TrackDetail(
            id=base.id,
            library_project_id=base.library_project_id,
            position=base.position,
            title=base.title,
            caption=base.caption,
            story=base.story,
            artwork=base.artwork,
            current_plan_version_id=base.current_plan_version_id,
            current_lyrics_version_id=base.current_lyrics_version_id,
            current_audio_version_id=current_audio.id if current_audio is not None else None,
            created_at=base.created_at,
            updated_at=base.updated_at,
            current_plan=current_plan,
            current_lyrics=current_lyrics,
            current_audio=current_audio,
        )

    async def patch(
        self, track_id: UUID, user_id: UUID, product_id: str, data: TrackPatch
    ) -> TrackOut:
        current = await self._tracks.get(track_id, user_id=user_id, product_id=product_id)
        if current is None:
            raise StudioNotFound
        changes: dict[str, object] = {}
        issues: list[DocumentIssue] = []
        if data.title is not msgspec.UNSET:
            changes["title"] = _normalize_title(data.title, issues)
        if data.caption is not msgspec.UNSET:
            caption = None if data.caption is None else normalize_text(data.caption) or None
            changes["caption"] = caption
        if data.story is not msgspec.UNSET:
            changes["story"] = normalize_block(data.story)
        collect_text_issues(msgspec.structs.replace(data, **changes), issues)
        if issues:
            raise StudioDocumentInvalid(tuple(issues))
        if not changes:
            return await build_track_out(
                self._session, current, user_id=user_id, product_id=product_id
            )
        updated = await self._tracks.update_fields(
            track_id,
            user_id=user_id,
            product_id=product_id,
            changes=changes,
        )
        if updated is None:
            raise StudioNotFound
        logger.info("studio.track_patched", track_id=str(track_id), fields=sorted(changes))
        return await build_track_out(self._session, updated, user_id=user_id, product_id=product_id)

    async def delete(self, track_id: UUID, user_id: UUID, product_id: str) -> None:
        """Delete a track and (by cascade) all its versions, audio versions, finished runs and
        finished Suno generations with their song versions (the songs stay in the user's Suno
        library).

        Positions of the others are kept. The holds the audio versions took are opaque to the
        database (no foreign key from a hold to the studio), so they are released explicitly,
        in the same transaction: collected under the track lock, released once the cascade has
        removed the rows that referenced them (a hold cannot be deleted under its audio version).

        Raises:
            StudioNotFound: No such track for the caller.
            RunInProgress: The track has a queued or running run.
            SunoGenerationInProgress: The track has a queued or submitted Suno generation.
            TakesInProgress: A take of one of its audio versions is queued or still rendering.
            FinalCutInProgress: A video of one of its audio versions is queued or being
                assembled.
        """
        # Lock order is always profile -> track, so a delete cannot interleave with a reorder.
        track = await self._tracks.get(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        await self._profiles.lock(track.library_project_id, user_id=user_id, product_id=product_id)
        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:  # deleted while waiting for the profile lock
            raise StudioNotFound
        # A cascade would delete a queued / running run - and its paid reservation - unrefunded.
        # Submit needs this track's lock too, so no run can become active after this check.
        if await self._runs.has_active_for_track(track_id):
            raise RunInProgress
        # A cascade would delete songs Suno is making, or has made, on the user's credits. A
        # submit needs this track's lock too, and the worker only moves active rows on.
        if await self._generations.has_active_for_track(track_id):
            raise SunoGenerationInProgress
        # A cascade would remove takes that are queued or still rendering - paid work (S4b-13).
        # A render needs this track's lock too (through its audio version), so none can be
        # queued after this check.
        if await StudioTakeRepository(self._session).has_in_flight_for_track(track_id):
            raise TakesInProgress
        cuts = StudioFinalCutRepository(self._session)
        if await cuts.has_in_flight_for_track(track_id, user_id=user_id, product_id=product_id):
            raise FinalCutInProgress
        # Taken under the track lock, which every attach needs too: no hold can appear after this.
        # The shot picks hold their takes' files; the cascade removes the picks and runs no
        # Python, so their holds are released here, with the audio versions' own.
        audio_hold_ids = await self._audio.hold_ids_of_track(track_id)
        pick_hold_ids = await StudioShotPickRepository(self._session).hold_ids_of_track(track_id)
        # Finished cuts pin their videos the same way; the videos stay in the library.
        cut_hold_ids = await cuts.hold_ids_of_track(
            track_id, user_id=user_id, product_id=product_id
        )
        artwork_hold_ids = [track.artwork_hold_id] if track.artwork_hold_id is not None else []
        hold_ids = [*audio_hold_ids, *pick_hold_ids, *cut_hold_ids, *artwork_hold_ids]
        await self._tracks.delete(track_id, user_id=user_id, product_id=product_id)
        await self._holds.release(hold_ids)
        logger.info(
            "studio.track_deleted",
            track_id=str(track_id),
            project_id=str(track.library_project_id),
            audio_version_count=len(audio_hold_ids),
            pick_holds=len(pick_hold_ids),
            cut_holds=len(cut_hold_ids),
            artwork_holds=len(artwork_hold_ids),
        )
