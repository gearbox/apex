"""Accepting and dismissing Suno generations: the request side (S2b, prompt §6 and §7.2).

A submit renders the track's plan and lyrics through the Suno export, refuses what Suno would
refuse, **freezes** the exact request body and queues it. It never calls Suno: the worker does
every network step, so the request is fast and a lost answer is recovered by retrying under the
same idempotency key. This module imports no Suno code (an architecture test).

One transaction on the request session (the route commits, then publishes), in this order:

1. a replay of the ``Idempotency-Key`` answers its generation (it writes nothing and calls no
   one, so no refusal applies to it);
2. the link must work and include ``credits:spend``;
3. the user's limits, under a per-user advisory lock of its own (the replay is checked again
   under it);
4. the track lock, then the render, the refusals and the song cap;
5. the generation and its usage-ledger row, in one savepoint.

Lock order: the per-user generation quota, then the track.

Logs carry ids, the voice source, the model name and counts: never the text, the voice id or a
URL.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import msgspec
import structlog
from sqlalchemy.exc import IntegrityError

from src.api.services.suno_generation.payload import SunoPayload, SunoPayloadControls
from src.core.enums import (
    ExternalProvider,
    StudioUsageKind,
    SunoGenerationStatus,
    SunoVoiceSource,
)
from src.core.suno_scopes import SUNO_SPEND_SCOPE
from src.core.uid import new_id
from src.db.integrity import violated_constraint
from src.db.models.studio import SUNO_GENERATION_USER_IDEMPOTENCY
from src.db.repositories.studio import (
    StudioArtistRepository,
    StudioDocumentVersionRepository,
    StudioProjectRepository,
    StudioTrackRepository,
    StudioUsageRepository,
)
from src.db.repositories.studio_suno import StudioSunoRepository
from src.studio.constraints import (
    MAX_SUNO_SONGS_PER_TRACK,
    SUNO_CLIP_TITLE_MAX,
    SUNO_CONTROL_DECIMALS,
    SUNO_SONGS_PER_GENERATION,
)
from src.studio.errors import (
    IdempotencyConflict,
    IdempotencyKeyRequired,
    StudioNotFound,
    SunoFieldsOverLimit,
    SunoGenerationBusy,
    SunoGenerationLimit,
    SunoLyricsRequired,
    SunoSongLimitReached,
    SunoSongPending,
    SunoVocalsOnInstrumental,
    SunoVoiceAndVocalGender,
)
from src.studio.services.mappers import decode_lyrics, require_current_row

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.studio import SunoExportOut
    from src.api.schemas.studio_suno import SunoGenerationCreate, SunoGenerationOut
    from src.api.services.external_accounts import ExternalAccountService
    from src.api.services.suno_generation.queries import SunoGenerationQueries
    from src.core.config import Settings
    from src.db.models.studio import StudioSunoGeneration, StudioTrack
    from src.studio.services.export import ExportService
    from src.studio.services.suno_generation_events import SunoGenerationEvents

__all__ = ["GenerationWrite", "SunoGenerationService"]

logger = structlog.get_logger(__name__)

_MAX_KEY_LENGTH: Final = 128


@dataclass(frozen=True, slots=True)
class GenerationWrite:
    """The answer of a submit, to be published once the transaction committed."""

    out: SunoGenerationOut
    row: StudioSunoGeneration
    created: bool
    """``False`` for an idempotent replay: nothing was written, nothing is published."""


def _request_hash(track_id: UUID, request: SunoGenerationCreate) -> str:
    """Identity of a submit: the track plus the body **as sent** (an omitted ``voice_id`` and a
    ``null`` one differ), never the resolved pair or voice, so a replay is the same generation
    even after the track's current pointers or the artist's voice moved."""
    return hashlib.sha256(f"{track_id}\n".encode() + msgspec.json.encode(request)).hexdigest()


class SunoGenerationService:
    """Request-scoped and commit-free."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        accounts: ExternalAccountService,
        export: ExportService,
        queries: SunoGenerationQueries,
        settings: Settings,
        events: SunoGenerationEvents,
    ) -> None:
        self._session = session
        self._accounts = accounts
        self._export = export
        self._queries = queries
        self._settings = settings
        self._events = events
        self._repo = StudioSunoRepository(session)
        self._tracks = StudioTrackRepository(session)
        self._versions = StudioDocumentVersionRepository(session)
        self._profiles = StudioProjectRepository(session)
        self._artists = StudioArtistRepository(session)
        self._usage = StudioUsageRepository(session)

    # -- submit ------------------------------------------------------------------------------

    async def submit(
        self,
        track_id: UUID,
        request: SunoGenerationCreate,
        *,
        idempotency_key: str | None,
        user_id: UUID,
        product_id: str,
    ) -> GenerationWrite:
        """Accept a generation (or replay it).

        The replay is looked up **before** anything can refuse: a replay writes nothing and calls
        no one, so no refusal applies to it. A client whose ``202`` was lost must learn that its
        generation exists, even if the link was disconnected, or lost spending, since.

        Args:
            track_id: The track to make songs of.
            request: The decoded body.
            idempotency_key: The ``Idempotency-Key`` header value.
            user_id: Owner scope.
            product_id: Product scope.

        Returns:
            The generation; ``created`` is ``False`` when the key and body match an earlier
            submit.

        Raises:
            IdempotencyKeyRequired: No usable key.
            IdempotencyConflict: The key belongs to a different request.
            ExternalProviderError: ``suno_not_connected``, ``suno_reauth_required`` or
                ``suno_scope_required``.
            SunoGenerationLimit: Too many generations in the last hour.
            SunoGenerationBusy: Too many generations in progress.
            StudioNotFound: The track or a named version is not the caller's.
            PlanRequired: The track has no current plan and none was named.
            LyricsIncompatibleWithPlan: The chosen lyrics do not fit the chosen plan.
            SunoFieldsOverLimit: A field Suno would get is over its limit.
            SunoLyricsRequired: A song that is not instrumental has no lyric line to sing.
            SunoVocalsOnInstrumental: A voice or a vocal gender named for an instrumental plan.
            SunoVoiceAndVocalGender: A voice (named or the artist's) and a vocal gender.
            SunoSongLimitReached: The track has no room for two more song versions.
        """
        key = self._valid_key(idempotency_key)
        request_hash = _request_hash(track_id, request)
        replay = await self._replay(key, request_hash, user_id, product_id)
        if replay is not None:
            return replay
        await self._accounts.require_scope(
            user_id, product_id, ExternalProvider.SUNO, SUNO_SPEND_SCOPE
        )
        await self._repo.lock_generation_quota(user_id)
        # An identical submit may have committed while this one waited for the lock: it must
        # replay, not be counted against its own limits.
        replay = await self._replay(key, request_hash, user_id, product_id)
        if replay is not None:
            return replay
        await self._check_limits(user_id, product_id)

        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        export = await self._export.render_suno(
            track_id,
            user_id,
            product_id,
            plan_version_id=request.plan_version_id,
            lyrics_version_id=request.lyrics_version_id,
        )
        self._refuse_over_limit(export)
        if not export.instrumental and not await self._sings(export, track_id, user_id, product_id):
            raise SunoLyricsRequired
        voice_id, voice_source = await self._voice(request, export, track, user_id, product_id)
        if voice_id is not None and request.vocal_gender is not None:
            raise SunoVoiceAndVocalGender
        await self._require_song_room(track_id, user_id, product_id)
        payload = _payload(export, request, voice_id)

        try:
            return await self._insert(
                track_id=track_id,
                key=key,
                request_hash=request_hash,
                export=export,
                payload=payload,
                voice_source=voice_source,
                user_id=user_id,
                product_id=product_id,
            )
        except IntegrityError as exc:
            if violated_constraint(exc, frozenset({SUNO_GENERATION_USER_IDEMPOTENCY})) is None:
                raise
            replay = await self._replay(key, request_hash, user_id, product_id)
            if replay is None:  # pragma: no cover - the violated row is committed or ours
                raise
            return replay

    async def publish(self, write: GenerationWrite) -> None:
        """Publish what ``write`` changed. Call strictly after the transaction committed."""
        if write.created:
            await self._events.updated(write.row, ())

    # -- dismiss -----------------------------------------------------------------------------

    async def dismiss(self, song_id: UUID, *, user_id: UUID, product_id: str) -> None:
        """Delete a song version. The song stays in the user's Suno library, and an audio version
        kept from it is untouched. A finished generation whose last song goes is deleted too.

        Raises:
            StudioNotFound: No such song for the caller.
            SunoSongPending: Its generation is still queued or submitted: the worker would lose
                track of a song it is polling.
        """
        song = await self._repo.get_song(song_id, user_id=user_id, product_id=product_id)
        if song is None:
            raise StudioNotFound
        # The generation lock serializes dismisses of its songs, so that the one that removes the
        # last of them sees that it did.
        generation = await self._repo.lock_generation(
            song.generation_id, user_id=user_id, product_id=product_id
        )
        if generation is None:
            raise StudioNotFound
        if SunoGenerationStatus(generation.status) in SunoGenerationStatus.active():
            raise SunoSongPending
        if not await self._repo.delete_song(song_id, user_id=user_id, product_id=product_id):
            raise StudioNotFound
        if not await self._repo.count_generation_songs(
            generation.id, user_id=user_id, product_id=product_id
        ):
            await self._repo.delete_generation(
                generation.id, user_id=user_id, product_id=product_id
            )
        logger.info(
            "suno_generation.song_dismissed", song_id=str(song_id), generation_id=str(generation.id)
        )

    # -- internals ---------------------------------------------------------------------------

    @staticmethod
    def _valid_key(raw: str | None) -> str:
        key = (raw or "").strip()
        if not key or len(key) > _MAX_KEY_LENGTH:
            raise IdempotencyKeyRequired
        return key

    async def _replay(
        self, key: str, request_hash: str, user_id: UUID, product_id: str
    ) -> GenerationWrite | None:
        """The generation an earlier submit with this key made, or ``None``; another body is
        409."""
        existing = await self._repo.get_by_key(
            user_id=user_id, product_id=product_id, idempotency_key=key
        )
        if existing is None:
            return None
        if existing.request_hash != request_hash:
            raise IdempotencyConflict
        out = await self._queries.describe(existing, user_id, product_id)
        return GenerationWrite(out=out, row=existing, created=False)

    async def _check_limits(self, user_id: UUID, product_id: str) -> None:
        """The hourly limit (the usage ledger, so nothing deleted resets it) and the active cap."""
        kinds = StudioUsageKind.suno_generations()
        await self._usage.purge_older_than_hour(user_id=user_id, product_id=product_id, kinds=kinds)
        recent = await self._usage.count_last_hour(
            user_id=user_id, product_id=product_id, kinds=kinds
        )
        if recent >= self._settings.suno_generations_per_user_per_hour:
            raise SunoGenerationLimit
        active = await self._repo.count_active(user_id=user_id, product_id=product_id)
        if active >= self._settings.suno_generations_active_per_user:
            raise SunoGenerationBusy

    @staticmethod
    def _refuse_over_limit(export: SunoExportOut) -> None:
        """Refuse every field Suno **would be sent** that is over its limit, naming them all."""
        sent = {
            "title": bool(export.title),
            "style": bool(export.style),
            # Styles to avoid are valid only with styles.
            "exclude": bool(export.style and export.exclude),
            "lyrics": not export.instrumental and bool(export.lyrics),
        }
        over = [
            name
            for name, is_sent in sent.items()
            if is_sent and not export.fields[name].within_limit
        ]
        if over:
            raise SunoFieldsOverLimit(over)

    async def _sings(
        self, export: SunoExportOut, track_id: UUID, user_id: UUID, product_id: str
    ) -> bool:
        """Whether the rendered pair has a lyric line. Section headers alone are not lyrics: they
        would pay for a song with no words. (The track lock keeps the version in place.)"""
        if export.lyrics_version_id is None:
            return False
        row = await self._versions.get_on_track(
            export.lyrics_version_id, track_id, user_id=user_id, product_id=product_id
        )
        # Every lyrics section holds at least one line.
        return bool(decode_lyrics(require_current_row(row)).sections)

    async def _voice(
        self,
        request: SunoGenerationCreate,
        export: SunoExportOut,
        track: StudioTrack,
        user_id: UUID,
        product_id: str,
    ) -> tuple[str | None, SunoVoiceSource]:
        """The voice to send and where it came from.

        An instrumental plan takes no vocals, by one rule for a voice and a vocal gender: either
        one named in the request is refused, and the artist's default voice is not applied.
        """
        voice = request.voice_id
        if export.instrumental:
            if isinstance(voice, str):
                raise SunoVocalsOnInstrumental("voice_id")
            if request.vocal_gender is not None:
                raise SunoVocalsOnInstrumental("vocal_gender")
            return None, SunoVoiceSource.NONE
        if voice is None:
            return None, SunoVoiceSource.NONE
        if not isinstance(voice, msgspec.UnsetType):
            return voice, SunoVoiceSource.REQUEST
        default = await self._artist_voice(track, user_id, product_id)
        return default, SunoVoiceSource.NONE if default is None else SunoVoiceSource.ARTIST

    async def _artist_voice(self, track: StudioTrack, user_id: UUID, product_id: str) -> str | None:
        profile = await self._profiles.get(
            track.library_project_id, user_id=user_id, product_id=product_id
        )
        if profile is None or profile.artist_id is None:
            return None
        artist = await self._artists.get(profile.artist_id, user_id=user_id, product_id=product_id)
        return None if artist is None else artist.suno_voice_id

    async def _require_song_room(self, track_id: UUID, user_id: UUID, product_id: str) -> None:
        """The song cap, counted under the track lock, with the songs queued generations will
        make: a hard cap."""
        songs = await self._repo.count_track_songs(track_id, user_id=user_id, product_id=product_id)
        queued = await self._repo.count_track_queued(
            track_id, user_id=user_id, product_id=product_id
        )
        if songs + SUNO_SONGS_PER_GENERATION * (queued + 1) > MAX_SUNO_SONGS_PER_TRACK:
            raise SunoSongLimitReached(MAX_SUNO_SONGS_PER_TRACK)

    async def _insert(
        self,
        *,
        track_id: UUID,
        key: str,
        request_hash: str,
        export: SunoExportOut,
        payload: SunoPayload,
        voice_source: SunoVoiceSource,
        user_id: UUID,
        product_id: str,
    ) -> GenerationWrite:
        """The generation and its ledger row in one savepoint: both, or neither."""
        async with self._session.begin_nested():
            row = await self._repo.insert_generation(
                generation_id=new_id(),
                user_id=user_id,
                product_id=product_id,
                track_id=track_id,
                idempotency_key=key,
                request_hash=request_hash,
                plan_version_id=export.plan_version_id,
                lyrics_version_id=export.lyrics_version_id,
                payload=payload.to_json(),
                voice_source=voice_source,
            )
            # Accepted: it counts towards the hourly limit however it ends.
            await self._usage.record(
                user_id=user_id, product_id=product_id, kind=StudioUsageKind.SUNO_GENERATION
            )
        logger.info(
            "suno_generation.accepted",
            generation_id=str(row.id),
            track_id=str(track_id),
            voice_source=voice_source.value,
            instrumental=payload.instrumental,
            model=payload.model,
        )
        out = await self._queries.describe(row, user_id, product_id)
        return GenerationWrite(out=out, row=row, created=True)


def _payload(
    export: SunoExportOut, request: SunoGenerationCreate, voice_id: str | None
) -> SunoPayload:
    """The exact Suno request body: the export's fields, each only when it has a value."""
    controls = None
    if request.controls is not msgspec.UNSET:
        values = request.controls
        if any(
            value is not None
            for value in (values.weirdness, values.style_influence, values.variety)
        ):
            controls = SunoPayloadControls(
                weirdness=(
                    None
                    if values.weirdness is None
                    else round(values.weirdness, SUNO_CONTROL_DECIMALS)
                ),
                style_influence=(
                    None
                    if values.style_influence is None
                    else round(values.style_influence, SUNO_CONTROL_DECIMALS)
                ),
                variety=values.variety,
            )
    return SunoPayload(
        instrumental=export.instrumental,
        title=export.title[:SUNO_CLIP_TITLE_MAX] or None,
        style=export.style or None,
        negative_style=(export.exclude or None) if export.style else None,
        lyrics=None if export.instrumental else export.lyrics or None,
        model=request.model,
        vocal_gender=request.vocal_gender,
        voice_id=voice_id,
        controls=controls,
    )
