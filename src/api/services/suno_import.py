"""Importing a song of the user's Suno library into a studio track (SL-4, SL-5, SL-6).

**One of five modules that join the Suno adapter and the studio.** It reads the song, brings its audio
in through the ordinary upload path (a library asset like any other), turns its lyrics and style
into plan and lyrics versions through the studio's own Suno text importer, and its word timing into
an ``aligner`` timeline that is never made current.

Order: the network first, then one transaction
----------------------------------------------
1. Read-only checks. First, whether this track already has the song: then the answer is that
   version (``200``: no Suno call, no write, and no limit applies). Only for a new import, the
   hourly limit (pre-check) and then the track's audio cap.
2. The song, and for ``documents="import"`` a **dry run** of the importer, so lyrics that cannot be
   imported are refused before anything is downloaded.
3. The timing, if wanted and the audio will link lyrics.
4. The audio: a file this user already has from this song is held again (no download, no second
   credit); otherwise Suno issues a URL, it is fetched at once, and the upload stores it. **The
   upload's flush is the request session's first write**, and it opens the transaction of step 5.
5. One transaction: under a per-user advisory lock, the replay check again (a second request for
   the same song may have finished while this one was downloading), the authoritative limit check
   and its ledger row; then the documents, the audio version, the timeline. The route commits.

Every Suno call happens before the first write, so no transaction waits on Suno; the read-only
transaction is ended before each network call, so no pooled connection idles behind one either.
(The token refresh commits on its own session, see ``external_accounts``.)

If anything after the upload fails, the commit included, the transaction is rolled back and the
stored object is deleted (best effort). A timing that cannot be mapped is **not** such a failure:
the download may have cost the user a credit, so the import is kept with ``timing_status:
"failed"``.

A mapping that times **no** line (the linked lyrics are not what Suno sang) is never saved
(:func:`_saveable`): the song import is kept with ``timing_status: "unmatched"``, and the later
timing route refuses with ``suno_timing_unmatched``.

Which documents the audio links
-------------------------------
:data:`DocumentsSource`: the importer's request maps ``documents`` onto it, and keeping a
generated song (``suno_generation/keep.py``) passes :class:`PinnedDocuments` - the plan and
lyrics versions the song was generated from, read again under the track lock, because they may
have been deleted since. Whichever the source, the pipeline - replay, reuse, ledger, credit loop,
one transaction, cleanup - is this one.

The download URL is used once, immediately. It is never stored, logged or returned. Logs carry
Apex ids, modes, counts and codes: never a Suno song id, a title, lyrics or a URL.
"""

from __future__ import annotations

import math
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, assert_never

import msgspec
import structlog

from src.api.schemas.integrations import (
    SunoSongImportOut,
    SunoTimelineImportOut,
    SunoTimingCounts,
)
from src.api.schemas.studio import (
    SunoImportRequest,
    TimelineCreate,
    TimelineSummaryOut,
    TrackAudioCreate,
)
from src.api.services.suno_song_options import plan_options_from_song
from src.core.enums import (
    ExternalProvider,
    StudioDocumentKind,
    StudioTimelineOrigin,
    StudioTrackAudioOrigin,
    StudioUsageKind,
)
from src.core.library_ref import LibraryAssetSource, format_asset_ref
from src.db.repositories.studio import (
    StudioDocumentVersionRepository,
    StudioTrackRepository,
    StudioUsageRepository,
)
from src.db.repositories.studio_track_audio import StudioTrackAudioRepository
from src.integrations.suno.download_format import download_format_for
from src.integrations.suno.errors import (
    SunoDownloadRequiresCredit,
    SunoImportLimit,
    SunoProcessing,
    SunoSongHasNoLyrics,
    SunoSongNotReady,
    SunoTimingProcessing,
    SunoTimingUnavailable,
    SunoTimingUnmatched,
    SunoUnavailable,
)
from src.studio.constraints import MAX_AUDIO_VERSIONS_PER_TRACK, collect_text_issues
from src.studio.errors import (
    AudioHasNoLyrics,
    AudioNotFromSuno,
    AudioVersionLimitReached,
    AudioVersionNotFound,
    DocumentIssue,
    ImportInvalid,
    StudioNotFound,
)
from src.studio.importers.suno_alignment import (
    AlignedPiece,
    AlignmentMappingError,
    AlignmentResult,
    map_alignment,
)
from src.studio.services.mappers import (
    decode_lyrics,
    decode_plan,
    require_current_row,
    require_current_rows,
)
from src.studio.services.track_audio import AudioSource

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

    from src.api.schemas.integrations import (
        SunoDocumentsMode,
        SunoSongImportRequest,
        SunoTimingStatus,
    )
    from src.api.schemas.studio import SunoImportOut, TimelineOut, TrackAudioOut
    from src.api.services.external_accounts import ExternalAccountService
    from src.api.services.user_content import UserContentService
    from src.core.config import Settings
    from src.db.models.studio import StudioDocumentVersion, StudioTrack
    from src.db.repositories.studio_track_audio import TrackAudioRow, TrackImportState
    from src.integrations.suno.port import (
        SunoClientPort,
        SunoDownloadFetcherPort,
        SunoSong,
        SunoWord,
    )
    from src.studio.documents import LyricsDocument, PlanDocument
    from src.studio.services.importer import SunoImportService
    from src.studio.services.timeline import TimelineService
    from src.studio.services.track_audio import TrackAudioService

__all__ = [
    "CurrentDocuments",
    "DocumentsSource",
    "ImportFromSong",
    "NoDocuments",
    "PinnedDocuments",
    "SongImportCommand",
    "SunoSongImport",
    "SunoSongImportService",
    "SunoTimelineImport",
    "abandon_upload",
    "aligned_pieces",
    "check_import_quota",
    "end_read_transaction",
    "suno_song_id_of",
]

logger = structlog.get_logger(__name__)


def suno_song_id_of(row: TrackAudioRow) -> str:
    """Return the Suno song id named by an audio version, or refuse a non-Suno version."""
    if row.origin != StudioTrackAudioOrigin.SUNO.value or row.external_ref is None:
        raise AudioNotFromSuno
    return row.external_ref


async def end_read_transaction(session: AsyncSession) -> None:
    """End a read-only request transaction before a network call; nothing has been written."""
    await session.commit()


def check_import_quota(recent: int, limit: int) -> None:
    """Raise the typed quota refusal when the shared Suno import budget is exhausted."""
    if recent >= limit:
        raise SunoImportLimit


async def abandon_upload(
    session: AsyncSession,
    uploads: UserContentService,
    uploaded_keys: Sequence[str],
) -> None:
    """Roll back a failed upload transaction, then discard every stored object it created."""
    try:
        await session.rollback()
    finally:
        for key in uploaded_keys:
            await uploads.discard_object(key)


_CONTENT_TYPES: Final = {"mp3": "audio/mpeg", "wav": "audio/wav"}
_TITLE_MAX: Final = 200
"""A track title's limit: a longer Suno title is left out (the plan keeps its own)."""


@dataclass(frozen=True, slots=True)
class ImportFromSong:
    """The song's title, style and lyrics become the track's current plan and lyrics."""


@dataclass(frozen=True, slots=True)
class CurrentDocuments:
    """The audio links the track's current plan and lyrics, whatever they are."""


@dataclass(frozen=True, slots=True)
class NoDocuments:
    """The audio links no documents."""


@dataclass(frozen=True, slots=True)
class PinnedDocuments:
    """The audio links exactly these versions of the track: what a generated song was made from.

    A pin is ``None`` once its version has been deleted. A plan pin is always set when a
    generation is made; ``sang_lyrics`` says whether lyrics were sent, so that a missing lyrics
    pin can be told apart from a song that never had lyrics.
    """

    plan_version_id: UUID | None
    lyrics_version_id: UUID | None
    sang_lyrics: bool


type DocumentsSource = ImportFromSong | CurrentDocuments | NoDocuments | PinnedDocuments


def _documents_source(mode: SunoDocumentsMode) -> DocumentsSource:
    """The public ``documents`` choice as a source."""
    match mode:
        case "import":
            return ImportFromSong()
        case "current":
            return CurrentDocuments()
        case "none":
            return NoDocuments()
        case _:
            assert_never(mode)


def _source_name(source: DocumentsSource) -> str:
    """The source's name for logs."""
    match source:
        case ImportFromSong():
            return "import"
        case CurrentDocuments():
            return "current"
        case NoDocuments():
            return "none"
        case PinnedDocuments():
            return "pinned"
        case _:
            assert_never(source)


@dataclass(frozen=True, slots=True)
class SongImportCommand:
    """One song import, whoever asks for it: the public request, or keeping a generated song."""

    song_id: str
    documents: DocumentsSource
    timing: bool
    confirm_download_credit: bool

    @classmethod
    def from_request(cls, request: SunoSongImportRequest) -> SongImportCommand:
        return cls(
            song_id=request.song_id,
            documents=_documents_source(request.documents),
            timing=request.timing,
            confirm_download_credit=request.confirm_download_credit,
        )


@dataclass(frozen=True, slots=True)
class _Links:
    """What the audio version will link, decided in the transaction."""

    report: SunoImportOut | None
    """The importer's report, for :class:`ImportFromSong`."""
    plan_version_id: UUID | None
    lyrics_version_id: UUID | None
    missing: bool = False
    """A pinned version was deleted, so the audio links less than the song was made from."""


@dataclass(frozen=True, slots=True)
class SunoSongImport:
    out: SunoSongImportOut
    created: bool
    """``False`` for a replay: this track already had the song."""


@dataclass(frozen=True, slots=True)
class SunoTimelineImport:
    out: SunoTimelineImportOut
    created: bool
    """``False`` when an identical timeline already existed."""


@dataclass(frozen=True, slots=True)
class _Asset:
    ref: str
    reused: bool
    uploaded_keys: tuple[str, ...] = field(default=(), repr=False)
    """The stored objects this request created; empty for a reused asset."""


@dataclass(frozen=True, slots=True)
class _Gathered:
    """Everything the transaction needs, fetched before it starts."""

    track_id: UUID
    command: SongImportCommand
    import_request: SunoImportRequest | None
    timing_status: SunoTimingStatus
    pieces: tuple[AlignedPiece, ...] | None
    asset: _Asset


def aligned_pieces(words: Sequence[SunoWord]) -> tuple[AlignedPiece, ...]:
    """Suno's pieces as the studio's mapping takes them: whole milliseconds, empty spans out."""
    return tuple(
        piece
        for word in words
        if math.isfinite(word.start_s) and math.isfinite(word.end_s)
        if (
            piece := AlignedPiece(
                text=word.text,
                start_ms=round(word.start_s * 1000),
                end_ms=round(word.end_s * 1000),
                success=word.success,
            )
        ).end_ms
        > piece.start_ms
    )


class SunoSongImportService:
    """Request-scoped: one session shared with the upload and every studio service."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        accounts: ExternalAccountService,
        suno: SunoClientPort,
        fetcher: SunoDownloadFetcherPort,
        uploads: UserContentService,
        importer: SunoImportService,
        audio: TrackAudioService,
        timelines: TimelineService,
        settings: Settings,
    ) -> None:
        self._session = session
        self._accounts = accounts
        self._suno = suno
        self._fetcher = fetcher
        self._uploads = uploads
        self._importer = importer
        self._audio_service = audio
        self._timelines = timelines
        self._settings = settings
        self._tracks = StudioTrackRepository(session)
        self._versions = StudioDocumentVersionRepository(session)
        self._audio = StudioTrackAudioRepository(session)
        self._usage = StudioUsageRepository(session)

    # ----------------------------------------------------------------------------------------
    # The song import
    # ----------------------------------------------------------------------------------------

    @asynccontextmanager
    async def importing(
        self,
        track_id: UUID,
        user_id: UUID,
        product_id: str,
        request: SunoSongImportRequest | SongImportCommand,
    ) -> AsyncIterator[SunoSongImport]:
        """Do the import; **the caller commits inside the block**.

        The public route passes its request; keeping a generated song passes a command with
        :class:`PinnedDocuments`.

        A failure after the upload - in the work, or in the caller's commit - rolls the
        transaction back and deletes the stored object, then re-raises.

        Raises:
            StudioNotFound: The track is not the caller's.
            ExternalProviderError: Not connected, or a Suno failure (the ``suno_*`` codes). For
                ``suno_processing`` and ``suno_download_requires_credit`` the client resolves it
                and sends the same request again.
            ImportInvalid: The song's text cannot become a plan and lyrics.
            StudioError: The track cannot take another audio version, among others.
            UserContentError: The upload refused the file (the typed audio errors).
        """
        command = (
            request
            if isinstance(request, SongImportCommand)
            else SongImportCommand.from_request(request)
        )
        replay = await self._precheck(track_id, user_id, product_id, command.song_id)
        if replay is not None:
            yield SunoSongImport(replay, created=False)
            return

        gathered = await self._gather(track_id, user_id, product_id, command)
        keys = gathered.asset.uploaded_keys
        try:
            result = await self._write(gathered, user_id, product_id)
        except BaseException:
            await self._abandon(keys)
            raise
        if result is None:
            # Another request imported this song into the track meanwhile: nothing of this one
            # is kept, and the answer is that request's version.
            await self._abandon(keys)
            state = await self._import_state(track_id, user_id, product_id, command.song_id)
            replay = await self._replay(state, track_id, user_id, product_id)
            if replay is None:  # deleted again in between: the client sends the request again
                raise SunoProcessing
            yield SunoSongImport(replay, created=False)
            return
        try:
            yield SunoSongImport(result, created=True)
        except Exception:
            await self._abandon(keys)
            raise
        logger.info(
            "suno_import.completed",
            track_id=str(track_id),
            audio_id=str(result.audio.id),
            documents=_source_name(command.documents),
            timing_status=result.timing_status,
            reused_asset=result.reused_asset,
        )

    async def _precheck(
        self, track_id: UUID, user_id: UUID, product_id: str, song_id: str
    ) -> SunoSongImportOut | None:
        """The read-only checks, before any call: the replay, then the hourly limit and the audio
        cap.

        The order matters: a replay writes nothing and calls no one, so no limit applies to it.

        Returns:
            The replay answer when this track already has the song, else ``None``.
        """
        # One statement: a song that lands meanwhile cannot count against the cap unseen.
        state = await self._import_state(track_id, user_id, product_id, song_id)
        replay = await self._replay(state, track_id, user_id, product_id)
        if replay is not None:
            return replay
        # A new import: refused here rather than after a download that may cost a credit. The
        # limit is decided again under the import lock, the cap under the track lock.
        recent = await self._usage.count_last_hour(
            user_id=user_id, product_id=product_id, kinds=StudioUsageKind.suno_imports()
        )
        check_import_quota(recent, self._settings.suno_imports_per_user_per_hour)
        if state.audio_count >= MAX_AUDIO_VERSIONS_PER_TRACK:
            raise AudioVersionLimitReached(MAX_AUDIO_VERSIONS_PER_TRACK)
        return None

    async def _replay(
        self, state: TrackImportState, track_id: UUID, user_id: UUID, product_id: str
    ) -> SunoSongImportOut | None:
        """The answer when ``state`` says the track already has the song, else ``None``. No limit
        or cap is checked here."""
        if state.imported_audio_id is None:
            return None
        existing = await self._audio_service.get(state.imported_audio_id, user_id, product_id)
        logger.info("suno_import.replayed", track_id=str(track_id), audio_id=str(existing.id))
        return SunoSongImportOut(
            audio=existing,
            documents=None,
            timing_status="skipped",
            timeline=None,
            timing_counts=None,
            reused_asset=False,
            documents_missing=False,
        )

    async def _import_state(
        self, track_id: UUID, user_id: UUID, product_id: str, song_id: str
    ) -> TrackImportState:
        state = await self._audio.import_state(
            track_id,
            user_id=user_id,
            product_id=product_id,
            external_provider=ExternalProvider.SUNO.value,
            external_ref=song_id,
        )
        if state is None:
            raise StudioNotFound
        return state

    # -- the network, and the upload --------------------------------------------------------

    async def _gather(
        self,
        track_id: UUID,
        user_id: UUID,
        product_id: str,
        command: SongImportCommand,
    ) -> _Gathered:
        song = await self._read_song(user_id, product_id, command.song_id)
        if song.status != "complete":
            raise SunoSongNotReady
        if song.duration_s is None:
            raise SunoSongNotReady

        import_request: SunoImportRequest | None = None
        links_lyrics = False
        match command.documents:
            case ImportFromSong():
                if not (song.lyrics or "").strip():
                    raise SunoSongHasNoLyrics
                import_request = self._import_request(song)
                preview = await self._importer.import_suno(
                    track_id, import_request, user_id, product_id
                )
                links_lyrics = preview.lyrics is not None
            case CurrentDocuments():
                _, lyrics_row = await self._current_pair(track_id, user_id, product_id)
                links_lyrics = lyrics_row is not None
            case NoDocuments():
                links_lyrics = False
            case PinnedDocuments(plan_version_id=plan, lyrics_version_id=lyrics):
                # Decided again under the track lock: a pinned version may still be deleted.
                links_lyrics = plan is not None and lyrics is not None
            case _:
                assert_never(command.documents)

        timing_status: SunoTimingStatus = "skipped"
        pieces: tuple[AlignedPiece, ...] | None = None
        if command.timing and links_lyrics:
            await self._end_read()
            alignment = await self._accounts.call_with_token(
                user_id,
                product_id,
                ExternalProvider.SUNO,
                lambda token: self._suno.get_lyrics_alignment(token, command.song_id),
            )
            timing_status = alignment.status
            if alignment.status == "complete":
                pieces = aligned_pieces(alignment.words)

        # Last: the upload's flush is this session's first write.
        asset = await self._asset(user_id, product_id, command, duration_s=song.duration_s)
        return _Gathered(
            track_id=track_id,
            command=command,
            import_request=import_request,
            timing_status=timing_status,
            pieces=pieces,
            asset=asset,
        )

    async def _read_song(self, user_id: UUID, product_id: str, song_id: str) -> SunoSong:
        await self._end_read()
        return await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.get_song(token, song_id),
        )

    @staticmethod
    def _import_request(song: SunoSong) -> SunoImportRequest:
        """The song as the three boxes the studio's Suno importer reads (a dry run).

        The Struct is built in code, which skips msgspec's decoding, so the limits it declares
        (and U+0000) are checked here, as for any server-built text.

        Raises:
            ImportInvalid: A box is longer than the importer takes.
        """
        title = (song.title or "").strip()
        request = SunoImportRequest(
            title=title if 0 < len(title) <= _TITLE_MAX else None,
            style=song.style or "",
            exclude=song.negative_style or "",
            lyrics=song.lyrics or "",
            suno_options=plan_options_from_song(song.options),
            dry_run=True,
        )
        issues: list[DocumentIssue] = []
        collect_text_issues(request, issues)
        if issues:
            raise ImportInvalid(tuple(issues))
        return request

    async def _current_pair(
        self, track_id: UUID, user_id: UUID, product_id: str
    ) -> tuple[StudioDocumentVersion | None, StudioDocumentVersion | None]:
        """The current plan and lyrics rows, read in one statement."""
        found = await self._tracks.get_with_current_versions(
            track_id, user_id=user_id, product_id=product_id
        )
        if found is None:
            raise StudioNotFound
        return require_current_rows(*found)

    async def _asset(
        self,
        user_id: UUID,
        product_id: str,
        command: SongImportCommand,
        *,
        duration_s: float,
    ) -> _Asset:
        """The song's audio as a library asset: reused if this user already has it, else
        downloaded and uploaded."""
        existing = await self._audio.find_asset_by_external(
            user_id=user_id,
            product_id=product_id,
            external_provider=ExternalProvider.SUNO.value,
            external_ref=command.song_id,
        )
        if existing is not None:
            return _Asset(ref=format_asset_ref(*existing), reused=True)

        data, fmt = await self._download(user_id, product_id, command, duration_s=duration_s)
        uploaded = await self._uploads.upload_image(
            user_id=user_id,
            data=data,
            filename=f"suno-{command.song_id}.{fmt}",
            content_type=_CONTENT_TYPES[fmt],
        )
        return _Asset(
            ref=format_asset_ref(LibraryAssetSource.UPLOAD, uploaded.id),
            reused=False,
            uploaded_keys=uploaded.storage_keys,
        )

    async def _download(
        self,
        user_id: UUID,
        product_id: str,
        command: SongImportCommand,
        *,
        duration_s: float,
    ) -> tuple[bytes, str]:
        configured = self._settings.suno_download_format
        fmt = download_format_for(configured, duration_s, self._settings.audio_upload_max_bytes)
        if fmt != configured:
            logger.info(
                "suno.download.format_fallback",
                song_id=command.song_id,
                duration_seconds=round(duration_s),
                max_mb=self._settings.audio_upload_max_mb,
            )
        await self._end_read()
        download = await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.request_download(
                token, command.song_id, fmt=fmt, confirm=command.confirm_download_credit
            ),
        )
        if download.status == "processing":
            raise SunoProcessing
        if download.status == "requires_credit":
            raise SunoDownloadRequiresCredit(download.credits_remaining)
        if download.url is None:  # the adapter refuses an "ok" without one
            raise SunoUnavailable
        # At once, and never again: the URL expires, and the next request asks for a new one.
        data = await self._fetcher.fetch(
            download.url, max_bytes=self._settings.audio_upload_max_bytes
        )
        return data, fmt

    async def _end_read(self) -> None:
        """End the read-only transaction before the next network call."""
        await end_read_transaction(self._session)

    # -- the transaction --------------------------------------------------------------------

    async def _write(
        self, gathered: _Gathered, user_id: UUID, product_id: str
    ) -> SunoSongImportOut | None:
        """Step 5. ``None``, with nothing written, when the track has the song by now."""
        # Held until commit, so one user's imports write one after another.
        await self._usage.lock_import_quota(user_id)
        state = await self._import_state(
            gathered.track_id, user_id, product_id, gathered.command.song_id
        )
        if state.imported_audio_id is not None:
            return None
        await self._count_import(user_id, product_id)
        links = await self._link_documents(gathered, user_id, product_id)
        plan_version_id, lyrics_version_id = links.plan_version_id, links.lyrics_version_id
        created = await self._audio_service.create(
            gathered.track_id,
            user_id,
            product_id,
            TrackAudioCreate(
                asset=gathered.asset.ref,
                plan_version_id=plan_version_id,
                lyrics_version_id=lyrics_version_id,
            ),
            source=AudioSource.suno(gathered.command.song_id),
        )

        timing_status = gathered.timing_status
        if links.missing and lyrics_version_id is None:
            # Nothing to time: the lyrics the song was made from are gone.
            timing_status = "skipped"
        timeline: TimelineSummaryOut | None = None
        counts: SunoTimingCounts | None = None
        if timing_status == "complete":
            # The documents the audio links now are what the mapping must fit.
            if gathered.pieces is None or lyrics_version_id is None or plan_version_id is None:
                timing_status = "skipped"
            else:
                mapped = await self._map_or_keep(
                    gathered.pieces,
                    created,
                    plan_version_id=plan_version_id,
                    lyrics_version_id=lyrics_version_id,
                    user_id=user_id,
                    product_id=product_id,
                )
                if mapped is None:
                    timing_status = "failed"
                else:
                    counts = _counts(mapped)
                    if _saveable(mapped):
                        saved, _ = await self._save_timeline(
                            created.id, mapped, user_id, product_id
                        )
                        timeline = _summary(saved)
                    else:
                        timing_status = "unmatched"

        return SunoSongImportOut(
            # Read again: it now counts the timeline.
            audio=await self._audio_service.get(created.id, user_id, product_id),
            documents=links.report,
            timing_status=timing_status,
            timeline=timeline,
            timing_counts=counts,
            reused_asset=gathered.asset.reused,
            documents_missing=links.missing,
        )

    async def _count_import(self, user_id: UUID, product_id: str) -> None:
        """The authoritative hourly limit, and this import's ledger row (rolled back with it).
        The caller holds the per-user import lock."""
        kinds = StudioUsageKind.suno_imports()
        await self._usage.purge_older_than_hour(user_id=user_id, product_id=product_id, kinds=kinds)
        recent = await self._usage.count_last_hour(
            user_id=user_id, product_id=product_id, kinds=kinds
        )
        check_import_quota(recent, self._settings.suno_imports_per_user_per_hour)
        await self._usage.record(
            user_id=user_id, product_id=product_id, kind=StudioUsageKind.SUNO_IMPORT
        )

    async def _link_documents(self, gathered: _Gathered, user_id: UUID, product_id: str) -> _Links:
        """What the audio version will link. Every source that writes or pins takes the track lock
        here (the lock order's first)."""
        match gathered.command.documents:
            case ImportFromSong():
                if gathered.import_request is None:  # set by the same match in ``_gather``
                    raise RuntimeError("a Suno import from the song has no importer request")
                # Takes the track lock; unchanged content writes no row.
                request = msgspec.structs.replace(gathered.import_request, dry_run=False)
                report = await self._importer.import_suno(
                    gathered.track_id, request, user_id, product_id
                )
                if report.plan_version is None:  # a real import always names its plan
                    raise RuntimeError("a Suno import returned no plan version")
                lyrics = report.lyrics_version
                return _Links(report, report.plan_version.id, None if lyrics is None else lyrics.id)
            case CurrentDocuments():
                track = await self._lock_track(gathered.track_id, user_id, product_id)
                return _Links(None, track.current_plan_version_id, track.current_lyrics_version_id)
            case NoDocuments():
                return _Links(None, None, None)
            case PinnedDocuments() as pinned:
                await self._lock_track(gathered.track_id, user_id, product_id)
                return await self._pinned_links(gathered.track_id, pinned, user_id, product_id)
            case _:
                assert_never(gathered.command.documents)

    async def _lock_track(self, track_id: UUID, user_id: UUID, product_id: str) -> StudioTrack:
        track = await self._tracks.lock(track_id, user_id=user_id, product_id=product_id)
        if track is None:
            raise StudioNotFound
        return track

    async def _pinned_links(
        self, track_id: UUID, pinned: PinnedDocuments, user_id: UUID, product_id: str
    ) -> _Links:
        """The pinned versions that still exist, read under the track lock (a version delete needs
        it too, so none can vanish before the write). Without its plan the audio links nothing;
        without its lyrics, the plan alone."""
        plan_id = await self._pinned_version(
            pinned.plan_version_id, track_id, StudioDocumentKind.PLAN, user_id, product_id
        )
        if plan_id is None:
            return _Links(None, None, None, missing=True)
        lyrics_id = await self._pinned_version(
            pinned.lyrics_version_id, track_id, StudioDocumentKind.LYRICS, user_id, product_id
        )
        lyrics_missing = lyrics_id is None and (
            pinned.lyrics_version_id is not None or pinned.sang_lyrics
        )
        return _Links(None, plan_id, lyrics_id, missing=lyrics_missing)

    async def _pinned_version(
        self,
        version_id: UUID | None,
        track_id: UUID,
        kind: StudioDocumentKind,
        user_id: UUID,
        product_id: str,
    ) -> UUID | None:
        if version_id is None:
            return None
        row = await self._versions.get_on_track(
            version_id, track_id, user_id=user_id, product_id=product_id
        )
        return row.id if row is not None and row.kind == kind.value else None

    async def _map_or_keep(
        self,
        pieces: tuple[AlignedPiece, ...],
        audio: TrackAudioOut,
        *,
        plan_version_id: UUID,
        lyrics_version_id: UUID,
        user_id: UUID,
        product_id: str,
    ) -> AlignmentResult | None:
        """The mapping, or ``None`` when it fails: the import is kept either way, because the
        download may have cost a credit and everything else in it is valid."""
        plan, lyrics = await self._linked_documents(
            audio.track_id, plan_version_id, lyrics_version_id, user_id, product_id
        )
        try:
            return map_alignment(pieces, plan=plan, lyrics=lyrics, duration_ms=audio.duration_ms)
        except AlignmentMappingError as exc:
            logger.error(  # noqa: TRY400 - codes only; a traceback adds nothing
                "suno_import.alignment_invalid", audio_id=str(audio.id), codes=list(exc.codes)
            )
        except Exception as exc:
            # The mapping is pure, so nothing is left half-done. Type only: a message could
            # quote lyrics.
            logger.error(  # noqa: TRY400
                "suno_import.alignment_failed", audio_id=str(audio.id), exc_type=type(exc).__name__
            )
        return None

    async def _linked_documents(
        self,
        track_id: UUID,
        plan_version_id: UUID,
        lyrics_version_id: UUID,
        user_id: UUID,
        product_id: str,
    ) -> tuple[PlanDocument, LyricsDocument]:
        plan = require_current_row(
            await self._versions.get_on_track(
                plan_version_id, track_id, user_id=user_id, product_id=product_id
            )
        )
        lyrics = require_current_row(
            await self._versions.get_on_track(
                lyrics_version_id, track_id, user_id=user_id, product_id=product_id
            )
        )
        return decode_plan(plan), decode_lyrics(lyrics)

    async def _save_timeline(
        self, audio_id: UUID, mapped: AlignmentResult, user_id: UUID, product_id: str
    ) -> tuple[TimelineOut, bool]:
        """Save the mapping as an ``aligner`` timeline, never current: the user reviews it."""
        return await self._timelines.create(
            audio_id,
            user_id,
            product_id,
            TimelineCreate(content=mapped.document, make_current=False),
            origin=StudioTimelineOrigin.ALIGNER,
        )

    async def _abandon(self, uploaded_keys: Sequence[str]) -> None:
        """Undo a failed import: roll back, then delete what this request stored."""
        await abandon_upload(self._session, self._uploads, uploaded_keys)

    # ----------------------------------------------------------------------------------------
    # The timing of an imported song, later
    # ----------------------------------------------------------------------------------------

    async def import_timeline(
        self, audio_id: UUID, user_id: UUID, product_id: str
    ) -> SunoTimelineImport:
        """Fetch Suno's timing of an imported audio version and save it as a timeline. The
        caller commits.

        Idempotent like every timeline create: the same timing and lyrics replay the same row.

        Raises:
            AudioVersionNotFound: No such audio version for the caller.
            AudioNotFromSuno: The version was not imported from Suno.
            AudioHasNoLyrics: It links no lyrics, so there is nothing to time.
            SunoTimingProcessing: Suno is still working the timing out.
            SunoTimingUnavailable: Suno has none.
            SunoTimingUnmatched: It times none of the linked lyric lines. Nothing is written.
            ExternalProviderError: Not connected, or another Suno failure.
            TimelineLimitReached: The version holds the maximum number of timelines.
        """
        row = await self._audio.get(audio_id, user_id=user_id, product_id=product_id)
        if row is None:
            raise AudioVersionNotFound
        song_id = suno_song_id_of(row)
        if row.lyrics_version_id is None:
            raise AudioHasNoLyrics

        await self._end_read()
        alignment = await self._accounts.call_with_token(
            user_id,
            product_id,
            ExternalProvider.SUNO,
            lambda token: self._suno.get_lyrics_alignment(token, song_id),
        )
        if alignment.status == "processing":
            raise SunoTimingProcessing
        if alignment.status == "unavailable":
            raise SunoTimingUnavailable

        # Track, then audio version (the lock order), so the links cannot change between the
        # mapping and the save.
        track = await self._tracks.lock(row.track_id, user_id=user_id, product_id=product_id)
        locked = (
            None
            if track is None
            else await self._audio.lock(audio_id, user_id=user_id, product_id=product_id)
        )
        if locked is None:
            raise AudioVersionNotFound
        if locked.plan_version_id is None or locked.lyrics_version_id is None:
            raise AudioHasNoLyrics
        plan, lyrics = await self._linked_documents(
            locked.track_id,
            locked.plan_version_id,
            locked.lyrics_version_id,
            user_id,
            product_id,
        )
        try:
            mapped = map_alignment(
                aligned_pieces(alignment.words),
                plan=plan,
                lyrics=lyrics,
                duration_ms=locked.duration_ms,
            )
        except AlignmentMappingError as exc:
            # Nothing was paid for here and there is nothing to keep: a bug, reported as one.
            logger.error(  # noqa: TRY400
                "suno_import.alignment_invalid", audio_id=str(audio_id), codes=list(exc.codes)
            )
            raise
        if not _saveable(mapped):
            raise SunoTimingUnmatched
        saved, created = await self._save_timeline(audio_id, mapped, user_id, product_id)
        return SunoTimelineImport(
            SunoTimelineImportOut(timeline=_summary(saved), timing_counts=_counts(mapped)),
            created=created,
        )


def _saveable(mapped: AlignmentResult) -> bool:
    """Whether a mapping is worth a timeline: it must time at least one line. The rule of both
    paths that save one.

    An empty timeline would tell the user that the song is timed, take one of the audio version's
    timeline slots, and freeze its plan and lyrics links - the very thing to change when the
    lyrics are not the ones Suno sang.
    """
    return mapped.lines_timed > 0


def _summary(timeline: TimelineOut) -> TimelineSummaryOut:
    """The timeline without its document (a ``TimelineOut`` would be encoded whole)."""
    return TimelineSummaryOut(
        id=timeline.id,
        audio_version_id=timeline.audio_version_id,
        track_id=timeline.track_id,
        version_number=timeline.version_number,
        parent_id=timeline.parent_id,
        origin=timeline.origin,
        is_complete=timeline.is_complete,
        is_current=timeline.is_current,
        created_at=timeline.created_at,
    )


def _counts(mapped: AlignmentResult) -> SunoTimingCounts:
    return SunoTimingCounts(
        lines_timed=mapped.lines_timed,
        lines_untimed=mapped.lines_untimed,
        words_dropped=mapped.words_dropped,
    )
